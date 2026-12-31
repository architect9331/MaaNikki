from __future__ import annotations

from datetime import datetime
import re
from task_control import TaskStopped, task_time as time

import cv2

from file_io import write_json
from client_config import logs_dir, parse_custom_param
from registration import agent_action
from maa.custom_action import CustomAction

from daily.planner import bell_notice, classify, select_energy, select_free
from daily.runtime import Executors, parameters
from daily.settings import ROOT, realm_settings
from daily import run_state
from adventure_report import try_record_adventure_entry


class DailyRun(Executors):
    def __init__(self, context, mode, task_id=None):
        super().__init__(context)
        self.mode = mode
        self.title = "朝夕心愿" if mode == "zhaoxi" else "星海拾光"
        self.prefix = "Zhaoxi" if mode == "zhaoxi" else "Xinghai"
        self.events = []
        self.attempted = set()
        self.successful = set()
        self.scans = []
        self.task_id = task_id
        self.deferred = False
        self.phase = "daily"
        self.rewards_ok = None
        self.return_main_ok = None
        self.handoff_page = None
        self.handoff_ok = None
        self.score_reads = []
        self.energy_exhausted = False
        self.last_energy_exhausted = False
        self.unexpected_unavailable = []
        self._energy_cache = {"inventory": None, "wardrobe_synced": False, "double_badges": None}

    def _select_unified_energy_card(self, pending, predicted, preferred, overrides):
        if len(pending) <= 1:
            return select_energy(pending, predicted, preferred)
        from account_state import AccountState
        from action.blessing_pursuit import glow_shortfall
        from action.double_rewards import load_realm_policy, material_mode_uses_default, overview_double_badges
        from collection.material_pursuit import goal_missing_baseline, load_catalogs, pick_realm_material_deficit
        from daily.gameplay import Gameplay

        clone = self.context.clone()
        if overrides:
            clone.override_pipeline(overrides)
        inspect_rt = Executors(clone)
        policy = load_realm_policy(inspect_rt)
        account = AccountState.for_runtime(ROOT, inspect_rt)
        crafting, scoring = load_catalogs()

        badges = self._energy_cache.get("double_badges")
        if badges is None:
            candidate_kinds = {c.rule.key for c in pending if c.rule and c.rule.key in policy["types"]}
            if policy["enabled"] and candidate_kinds and self.ui.realm_overview():
                badges = overview_double_badges(self, self.capture(), candidate_kinds)
            else:
                badges = set()
            self._energy_cache["double_badges"] = badges

        ranks = {}
        role_cached = None
        for card in pending:
            kind = card.rule.key
            has_need = False
            goal_rank = 99
            if kind in ("jihua", "monster"):
                use_default, _ = material_mode_uses_default(policy, kind)
                if not use_default:
                    if role_cached is None:
                        role_cached = account.load()
                    ready_goals = [
                        g for g in policy["queue_goals"]
                        if goal_missing_baseline(g, role_cached, crafting, scoring, realm=kind, allow_tab2_init=False) is None
                    ]
                    if not ready_goals:
                        has_need = kind in badges
                    else:
                        picked, inv, synced, _ = pick_realm_material_deficit(
                            inspect_rt,
                            account,
                            kind,
                            ready_goals,
                            inventory=self._energy_cache.get("inventory"),
                            multiplier=1,
                            wardrobe_synced=True,
                            crafting=crafting,
                            scoring=scoring,
                            allow_scan=False,
                        )
                        self._energy_cache["inventory"] = inv
                        self._energy_cache["wardrobe_synced"] = synced
                        if picked:
                            has_need = True
                            goal_rank = policy["queue_goals"].index(picked[0])
                else:
                    has_need = kind in badges
            elif kind == "bless":
                if policy["bless_mode"] == "glow_pursuit":
                    if role_cached is None:
                        role_cached = account.load()
                    shortfall = glow_shortfall(inspect_rt, role_cached, "auto")
                    has_need = bool(shortfall)
                    if shortfall and "glow" in policy["queue_goals"]:
                        goal_rank = policy["queue_goals"].index("glow")
                else:
                    has_need = kind in badges

            double_active = kind in badges and kind in policy["types"] and has_need
            ranks[card.slot] = (
                not double_active,
                goal_rank,
                kind != preferred,
                Gameplay.MIN_ENERGY.get(kind, 40),
                -card.rule.score,
            )
        return select_energy(pending, predicted, preferred, rank_key=lambda c: ranks[c.slot])

    def has_unexpected_failure(self):
        if self.unexpected_unavailable:
            return True
        for event in self.events:
            task = event.get("task")
            if not task or event.get("success"):
                continue
            if task == "upgrade":
                if (event.get("result") or {}).get("status") == "failed":
                    return True
            elif task in ("jihua", "bless", "monster"):
                if not event.get("exhausted"):
                    return True
            else:
                return True
        return False

    def skip_reason(self, card, allow_energy):
        rule = card.rule
        if not rule.executor:
            return "尚未收获或需单独执行" if rule.key == "dig" else "需手动完成"
        if not self.task_selected(self.mode, rule.key):
            return "已在任务选项中关闭"
        if rule.energy and not allow_energy:
            return "已关闭「允许用活跃能量补足心愿积分」"
        if rule.route:
            return "缺少已校准的路线或当前交互位置不匹配"
        return "当前条件未满足"

    def shortfall_message(self, score, cards, allow_energy, *, claimed=True, unexpected=False):
        unfinished = [c for c in cards if not (c.rule and c.rule.key in self.successful)]
        realm_cards = [c for c in unfinished if c.rule and c.rule.energy and c.rule.key != "energy"]
        realm_names = "、".join(dict.fromkeys(c.rule.label for c in realm_cards))
        disabled = [c for c in unfinished
                    if self.mode == "xinghai" and c.rule and c.rule.executor
                    and not self.task_selected(self.mode, c.rule.key)]
        disabled_names = "、".join(dict.fromkeys(c.rule.label for c in disabled))
        failed = [c for c in unfinished
                  if c.slot in self.attempted and c.rule and not c.rule.energy
                  and c.rule.key not in self.successful
                  and (c.rule.key != "upgrade"
                       or getattr(self, "daily_upgrade_result", {}).get("status") == "failed")]
        failed_names = "、".join(dict.fromkeys(c.rule.label for c in failed))
        failed_realms = "、".join(dict.fromkeys(
            c.rule.label for c in realm_cards
            if any(e.get("slot") == c.slot and not e.get("success") and not e.get("exhausted")
                   for e in self.events)))
        unavailable_names = "、".join(dict.fromkeys(self.unexpected_unavailable))
        manual = [c for c in unfinished if not c.rule or not c.rule.executor]
        manual_names = "、".join(dict.fromkeys(
            (c.rule.label if c.rule else "未适配项目") for c in manual))
        energy_unfinished = any(c.rule and c.rule.key == "energy" for c in unfinished)
        realm_first = self.mode == "zhaoxi" and run_state.realm_preceded_zhaoxi()

        if not claimed:
            return f"{self.title}当前实际 {score}/500，且奖励未能确认领取。"
        if unexpected:
            if failed_names:
                return f"{self.title}当前实际 {score}/500，未达标。「{failed_names}」执行未完成，请检查相关地图、能力或界面状态。"
            if failed_realms:
                return f"{self.title}当前实际 {score}/500，未达标。「{failed_realms}」补分未完成，请确认对应幻境关卡和快速挑战已解锁。"
            if unavailable_names:
                return f"{self.title}当前实际 {score}/500，未达标。「{unavailable_names}」缺少可用路线或前置条件未满足。"
            return f"{self.title}当前实际 {score}/500，存在未完成的自动步骤。"

        prefix = f"{self.title}当前 {score}/500，已领取已解锁奖励；"
        if self.mode == "zhaoxi" and realm_cards and not allow_energy:
            if realm_first:
                return (prefix + f"「{realm_names}」因关闭活跃能量补分未执行（且幻境挑战排在前面已先消耗体力），"
                        "其余心愿需手动完成。")
            return prefix + f"「{realm_names}」因关闭「允许用活跃能量补足心愿积分」未执行，其余心愿需手动完成。"
        if self.mode == "zhaoxi" and realm_cards and self.energy_exhausted:
            if realm_first:
                return (prefix + f"因「幻境挑战」排在前面已先消耗活跃能量，剩余体力不足以完成「{realm_names}」，"
                        "其余心愿需手动完成。")
            return prefix + f"当前活跃能量不足以完成「{realm_names}」，其余心愿需手动完成。"
        if disabled_names:
            return prefix + f"「{disabled_names}」已在任务选项中关闭，其余项目需手动完成。"
        if self.mode == "zhaoxi" and energy_unfinished and not manual_names:
            return prefix + "「消耗活跃能量」尚未完成，可在后续运行「幻境挑战」或手动补足。"
        if manual_names:
            return prefix + f"剩余心愿（{manual_names}）需手动完成。"
        return prefix + "剩余心愿需手动完成。"

    def open_page(self):
        ready = f"MaaNikki_{self.prefix}_DailyReady"
        if self.hit(ready) and self.ui.wait_page(ready):
            return True
        entrance = f"MaaNikki_{self.prefix}_Entrance"
        return self.ui.calendar() and self.click_template(entrance)

    def open_score_page(self):
        """Wait until the right-side score track settles instead of blindly sleeping 1.5s."""
        if self.stopped or not self.open_page():
            return False
        import numpy as np
        # Track region [1080, 135, 145, 365] covers score digits, star pointer and milestone circles.
        started = time.monotonic()
        settle_after = started + 0.25
        deadline = started + 1.5
        prev_crop = None
        while not self.stopped:
            frame = self.capture()
            now = time.monotonic()
            if frame is not None and getattr(frame, "ndim", 0) >= 2 and frame.shape[0] >= 500 and frame.shape[1] >= 1225:
                crop = frame[135:500, 1080:1225]
                if now >= settle_after and prev_crop is not None and crop.shape == prev_crop.shape:
                    if float(np.mean(cv2.absdiff(crop, prev_crop))) < 1.5:
                        return not self.stopped
                prev_crop = crop.copy()
            if now >= deadline:
                break
            if not self.pause(0.15):
                return False
        return not self.stopped

    def score(self):
        from daily.score import (
            SCORE_COLUMN_ROI,
            active_milestone_y,
            locate_score_pointer,
            reward_track_unlit,
            score_digit_roi,
            score_image,
        )
        node = f"MaaNikki_{self.prefix}_Score"
        ready = f"MaaNikki_{self.prefix}_DailyReady"
        previous = None
        last_image = None
        last_roi = list(SCORE_COLUMN_ROI)

        def _read_digits_at(attempt_idx, anchor_y, prefix, pointer_val):
            nonlocal last_roi
            dx, dy, dw, dh = score_digit_roi(anchor_y, image.shape[:2])
            last_roi = [dx, dy, dw, dh]
            crop = image[dy:dy + dh, dx:dx + dw]
            for method, frame in ((f"{prefix}_glyphs", score_image(crop)), (f"{prefix}_original", crop)):
                if frame is None:
                    continue
                result = self.recognize(node, {"roi": [0, 0, frame.shape[1], frame.shape[0]],
                                               "only_rec": True, "threshold": .8}, image=frame)
                text = getattr(getattr(result, "best_result", None), "text", "").strip()
                self.score_reads.append({
                    "attempt": attempt_idx + 1, "method": method,
                    "pointer": list(pointer_val) if pointer_val else None,
                    "anchor_y": anchor_y, "roi": last_roi, "text": text,
                    "hit": bool(result and result.hit),
                    "raw": [getattr(item, "text", "") for item in
                            (getattr(result, "all_results", None) or [])],
                })
                if result and result.hit and re.fullmatch(r"[1-5]00", text):
                    return int(text)
            return None

        for attempt in range(5):
            image = self.capture()
            if image is None:
                return None
            last_image = image
            value = None
            pointer = locate_score_pointer(image)
            if pointer is not None:
                value = _read_digits_at(attempt, pointer[1], "pointer", pointer)
            if value is None:
                track_y = active_milestone_y(image)
                if track_y is not None and (pointer is None or abs(track_y - pointer[1]) > 8):
                    value = _read_digits_at(attempt, track_y, "track", pointer)
            if value is None:
                col_roi = list(SCORE_COLUMN_ROI)
                result = self.recognize(node, {"roi": col_roi, "only_rec": False, "threshold": .8}, image=image)
                all_items = getattr(result, "all_results", None) or []
                matches = sorted({
                    int(getattr(item, "text", "").strip())
                    for item in all_items
                    if re.fullmatch(r"[1-5]00", getattr(item, "text", "").strip())
                    and getattr(item, "score", 1.0) >= 0.8
                })
                best_text = getattr(getattr(result, "best_result", None), "text", "").strip()
                self.score_reads.append({
                    "attempt": attempt + 1, "method": "column_ocr", "pointer": list(pointer) if pointer else None,
                    "roi": col_roi, "text": best_text, "hit": bool(result and result.hit),
                    "matches": matches,
                    "raw": [getattr(item, "text", "") for item in all_items],
                })
                if len(matches) == 1:
                    value = matches[0]
            if value is None:
                # In v3.0 每日灵感, 0 points omits the `<score> ★` badge completely.
                # Only conclude 0 when the target tab, right-side refresh header, and
                # all 5 unlit milestone circles are confirmed on the same frame.
                # Do not gate on `pointer is None` because a reward preview tooltip
                # hovering over SCORE_POINTER_ROI can contain a 4-point star icon.
                tab_ok = bool(getattr(self.recognize(ready, image=image), "hit", False))
                hint_ok = bool(getattr(self.recognize("MaaNikki_Daily_RefreshHint", image=image), "hit", False))
                unlit = reward_track_unlit(image)
                self.score_reads.append({
                    "attempt": attempt + 1, "method": "zero_track",
                    "tab_ok": tab_ok, "hint_ok": hint_ok, "unlit": unlit,
                })
                if tab_ok and hint_ok and unlit:
                    value = 0
            if value is not None and previous == value:
                return value
            previous = value
            if attempt < 4 and not self.pause(.16 if value is not None else .22):
                break
        if last_image is not None:
            if not self.stopped:
                self.diagnostic("daily_score", "无法可靠读取日常积分", details={
                    "mode": self.mode, "roi": last_roi, "reads": self.score_reads[-8:]})
            try:
                directory = logs_dir(ROOT) / "daily"
                directory.mkdir(parents=True, exist_ok=True)
                name = f"{self.mode}-score-{datetime.now():%Y%m%d-%H%M%S-%f}.png"
                from diagnostics import save_image
                if save_image(directory / name, last_image, roi=last_roi):
                    self.score_reads.append({"failure_image": name, "roi": last_roi})
            except (OSError, cv2.error):
                pass
        return None

    def read_card(self, slot, center, roi, *, prev_text=None, prev_crop=None):
        import numpy as np
        deadline = time.monotonic()+25
        previous = None
        rx, ry, rw, rh = [int(v) for v in roi]
        record = {"slot": slot, "center": center, "raw": "", "stable": False,
                  "finished": False, "classification": None, "notice_frames": 0}
        prev_clean = re.sub(r"\s+", "", prev_text or "") if prev_text else ""
        waited_switch = 0
        while not self.stopped and time.monotonic() < deadline:
            image = self.capture()
            if image is None:
                break
            # If the detail pane pixels have not changed after clicking a new slot,
            # wait briefly before spending an OCR call on the stale card.
            if (prev_crop is not None and waited_switch < 4
                    and getattr(image, "ndim", 0) >= 2
                    and image.shape[0] >= ry + rh and image.shape[1] >= rx + rw):
                cur_crop = image[ry:ry + rh, rx:rx + rw]
                if cur_crop.shape == prev_crop.shape and float(np.mean(cv2.absdiff(cur_crop, prev_crop))) < 1.2:
                    waited_switch += 1
                    if not self.pause(.08):
                        break
                    continue
            text = self.text(roi, image=image)
            record["raw"] = text
            if bell_notice(text):
                if not record["notice_frames"]:
                    self.log("摇铃提示遮挡了任务文字，等待提示消失后继续识别。")
                record["notice_frames"] += 1
                previous = None
            elif text.strip():
                clean_now = re.sub(r"\s+", "", text)
                if prev_clean and clean_now == prev_clean and waited_switch < 5:
                    waited_switch += 1
                    previous = None
                    if not self.pause(.12):
                        break
                    continue
                card = classify(self.mode, text, slot)
                finished = self.recognize(f"MaaNikki_{self.prefix}_DailyFinished", image=image)
                marker = bool(finished and finished.hit)
                signature = (card.rule.key if card.rule else clean_now,
                             card.remaining, marker)
                # Fast-path single-frame accept for known rules with clean progress/marker
                # and no bell-notice obstruction; keep two-frame confirmation for unknown
                # tasks, ambiguous progress, or after a bell notice disappears.
                fast_accept = (
                    record["notice_frames"] == 0
                    and card.rule is not None
                    and (card.remaining is not None or marker)
                    and (not prev_clean or clean_now != prev_clean)
                )
                if fast_accept or signature == previous:
                    complete = card.remaining == 0 or marker and card.remaining is None
                    record.update(stable=True, finished=complete, finished_marker=marker,
                                  classification=card.rule.key if card.rule else None,
                                  remaining=card.remaining)
                    self.scans.append(record)
                    return card, complete
                previous = signature
            else:
                previous = None
            if not self.pause(.22 if record["notice_frames"] == 0 else .4):
                break
        record["reason"] = "stopped" if self.stopped else "unreadable_or_obscured"
        self.scans.append(record)
        self.log(f"第 {slot+1} 项任务文字一直被遮挡或未能稳定读取，本次停止，请稍后重试。")
        return None

    def scan(self):
        fields = parameters(self.context, f"MaaNikki_{self.prefix}_DailyLayout")
        cards = []
        centers = fields["card_centers"]
        roi = fields["detail_roi"]
        rx, ry, rw, rh = [int(v) for v in roi]
        prev_text = None
        prev_crop = None
        for slot, center in enumerate(centers):
            if slot > 0:
                cur = self.frame()
                if (cur is not None and getattr(cur, "ndim", 0) >= 2
                        and cur.shape[0] >= ry + rh and cur.shape[1] >= rx + rw):
                    prev_crop = cur[ry:ry + rh, rx:rx + rw].copy()
                else:
                    prev_crop = None
            if not self.action("Click", target=center) or not self.pause(0.1):
                return None
            result = self.read_card(slot, center, roi, prev_text=prev_text, prev_crop=prev_crop)
            if result is None:
                return None
            card, finished = result
            prev_text = self.scans[-1].get("raw") if self.scans else None
            if finished:
                continue
            cards.append(card)
            if not card.rule:
                self.log(f"第 {slot+1} 项暂无法自动处理：{card.text}。")
        return cards

    def claim(self):
        session = self._active_hud_session()
        if session is not None:
            session.set_stage_label("领取奖励")
        name = f"MaaNikki_Claim{self.prefix}Rewards"
        if not (self.context.get_node_data(name) or {}).get("enabled", True):
            self.rewards_ok = True
            return True
        self.rewards_ok = self.run(name, {name: {"next": []}})
        return self.rewards_ok

    @staticmethod
    def _active_hud_session():
        from task_control import active_session
        return active_session()

    def check_group(self):
        if not self.open_score_page():
            return None
        score = self.score()
        if score is not None:
            self.log(f"{self.title}本批执行后实际积分：{score}/500。", detail=True)
        return score

    def free_batch(self, available, score):
        predicted = score
        while not self.stopped and predicted < 500:
            remaining = [c for c in available if c.slot not in self.attempted]
            chosen = select_free(remaining, predicted)
            if not chosen:
                break
            card = chosen[0]
            self.attempted.add(card.slot)
            rule = card.rule
            session = self._active_hud_session()
            if session is not None:
                session.set_stage_label(rule.label)
            self.log(f"正在完成{self.title}：{rule.label}（{rule.score} 分，不消耗活跃能量）。",
                     ui_text=f"{self.title}：{rule.label}。")
            linked = rule.key == "animal_one" and "animal_three" in self.successful
            ok = linked or self.execute(self.mode, card)
            event = {"slot": card.slot, "task": rule.key, "success": ok, "linked": linked}
            if rule.key == "upgrade":
                event["result"] = getattr(self, "daily_upgrade_result", None)
            self.events.append(event)
            if ok:
                predicted += rule.score
                self.successful.add(rule.key)
            elif rule.key != "upgrade" or getattr(self, "daily_upgrade_result", {}).get("status") == "failed":
                self.log(f"{rule.label}未完成，尝试其他可执行任务。")
            if not self.main():
                break
        return predicted

    def save_report(self, score):
        directory = logs_dir(ROOT) / "daily"
        stamp = datetime.now()
        unexpected = self.has_unexpected_failure()
        operation_failed = (score is None or self.rewards_ok is False or self.handoff_ok is False
                            or (score != 500 and not self.deferred and unexpected))
        report = {
            "time": stamp.isoformat(timespec="seconds"), "mode": self.mode,
            "actual_score": score, "score_complete": score == 500,
            "complete": score == 500 and not self.stopped and not operation_failed,
            "rewards_ok": self.rewards_ok, "returned_main": self.return_main_ok,
            "handoff_page": self.handoff_page, "handoff_ok": self.handoff_ok,
            "phase": self.phase, "pending_energy_review": self.deferred and not self.stopped,
            "stopped": bool(self.stopped),
            "status": "stopped" if self.stopped else "failed" if operation_failed else "complete" if score == 500 else
                      "awaiting_energy_review" if self.deferred else "incomplete",
            "events": self.events, "scans": self.scans, "score_reads": self.score_reads,
        }
        write_json(directory / f"{self.mode}-latest.json", report)
        write_json(directory / f"{self.mode}-{stamp.strftime('%Y%m%d-%H%M%S-%f')}.json", report)
        if score is not None:
            reward_hint = " · 已领奖" if self.rewards_ok else ""
            try_record_adventure_entry(
                ROOT,
                self,
                category="daily",
                task=self.mode,
                title=self.title,
                detail=f"积分 {score}/500{reward_hint}",
                runs=1,
                meta={"score": int(score), "rewards_ok": bool(self.rewards_ok)},
                status="completed" if score == 500 else "partial",
            )

    def run_daily(self):
        score = None

        def steps():
            nonlocal score
            session = self._active_hud_session()
            if session is not None:
                session.set_task_label(self.title, reset_stage=True)
            self.account_uid()
            if self.mode == "zhaoxi":
                run_state.clear(self)
            if not self.open_score_page():
                self.log(f"未能打开{self.title}页面。")
                return False
            score = self.score()
            if score is None:
                self.log(f"无法可靠读取{self.title}积分，停止自动执行，不消耗活跃能量。")
                return False
            if score == 500:
                self.log(f"{self.title}已达 500 分，领取可领取奖励。")
                return self.claim()
            options = self.setting(self.mode)
            if not options.get("auto_complete", True):
                self.log(f"{self.title}当前 {score}/500，仅领取已经解锁的奖励。")
                return self.claim()
            allow_energy = self.mode == "zhaoxi" and options.get("allow_energy", True)
            cards = self.scan()
            if cards is None:
                return False
            available = []
            for card in cards:
                if self.available(self.mode, card):
                    available.append(card)
                elif card.rule and card.rule.key != "energy":
                    if (card.rule.executor and self.task_selected(self.mode, card.rule.key)
                            and (not card.rule.energy or allow_energy)):
                        self.unexpected_unavailable.append(card.rule.label)
                    reason = self.skip_reason(card, allow_energy)
                    self.log(f"{card.rule.label}：{reason}，本轮跳过。", detail=True)
            upgrade_card = next((c for c in available if c.rule.key == "upgrade"), None)
            later_realm = run_state.planned_realm() if self.mode == "zhaoxi" and upgrade_card else None
            wait_collection = bool(later_realm and later_realm["collection"])
            free = [c for c in available if not c.rule.energy
                    and not (wait_collection and c.rule.key == "upgrade")]
            if wait_collection:
                self.log("朝夕心愿：升级祝福闪光留待本轮全收集处理后复核。", detail=True)
            expected_free = sum(c.rule.score for c in free)
            self.log(f"当前 {score}/500；可执行的不耗活跃能量任务预计贡献 {expected_free} 分。"
                     + ("优先仅使用这些任务凑分。" if score+expected_free >= 500 else
                        "先做这些任务，不足部分再考虑当天幻境。" if allow_energy else
                        "先做这些任务；已关闭活跃能量补分，不会挑战幻境。" if self.mode == "zhaoxi" else
                        "先做可执行任务；其余任务不会使用幻境活跃能量补分。"),
                     ui_text=f"{self.title}：当前 {score}/500，开始完成任务。")
            while score < 500 and any(c.slot not in self.attempted for c in free) and not self.stopped:
                if not self.main():
                    return False
                self.free_batch(free, score)
                score = self.check_group()
                if score is None:
                    self.log("本批积分识别失败，不继续消耗活跃能量。")
                    return False
                # Every batch consumes at least one unattempted card. Recheck
                # only between batches, but exhaust free alternatives before
                # any energy supplement when predicted points were optimistic.
            if score < 500 and self.mode == "zhaoxi":
                energy = [c for c in available if c.rule.energy and c.rule.key != "energy"]
                if energy:
                    preferred, overrides = realm_settings()
                    predicted = score
                    pending = list(energy)
                    while predicted < 500 and pending and not self.stopped:
                        card = self._select_unified_energy_card(pending, predicted, preferred, overrides)
                        pending.remove(card)
                        session = self._active_hud_session()
                        if session is not None:
                            session.set_stage_label(card.rule.label)
                        self.log(f"不耗活跃能量任务不足，使用{card.rule.label}补分；保留其余活跃能量。")
                        self.last_energy_exhausted = False
                        ok = self.energy(card, preferred, overrides, cache=self._energy_cache)
                        self.events.append({"slot": card.slot, "task": card.rule.key, "success": ok,
                                            "exhausted": bool(not ok and self.last_energy_exhausted)})
                        if ok:
                            predicted += card.rule.score
                            self.successful.add(card.rule.key)
                    score = self.check_group()
                    if score is None:
                        return False
                    if (score < 500 and upgrade_card and not wait_collection
                            and "bless" in self.successful
                            and getattr(self, "daily_upgrade_result", {}).get("status") == "no_candidate"):
                        self.log("朝夕心愿：刷取已完成，尝试升级新获得的祝福闪光。")
                        self.attempted.discard(upgrade_card.slot)
                        self.free_batch([upgrade_card], score)
                        score = self.check_group()
                        if score is None:
                            return False
            elif not free:
                # Still on the task page if there were no actions at all.
                if not self.open_page():
                    return False
            if not self.open_page():
                return False
            claimed = self.claim()
            if score == 500:
                self.log(f"{self.title}已完成 500 分，奖励处理结束。" if claimed else
                         f"{self.title}已达 500 分，但奖励未能确认领取。")
                return claimed
            energy_card = next((card for card in cards if card.rule and card.rule.key == "energy"), None)
            pending_upgrade = (upgrade_card if upgrade_card and "upgrade" not in self.successful
                               and later_realm and (wait_collection or later_realm["kind"] == "bless"
                               and getattr(self, "daily_upgrade_result", {}).get("status") == "no_candidate")
                               else None)
            if (claimed and self.mode == "zhaoxi" and (energy_card or pending_upgrade)
                    and self.task_id is not None):
                self.deferred = run_state.defer(self, self.task_id, score, energy_card,
                                                upgrade_card=pending_upgrade)
                if self.deferred:
                    followup = "处理待补升级并复核积分和领奖" if pending_upgrade else "复核积分和领奖"
                    self.log(f"朝夕心愿当前 {score}/500，将在本轮幻境挑战后{followup}。")
                    return claimed
            unexpected = self.has_unexpected_failure()
            summary = self.shortfall_message(score, cards, allow_energy,
                                             claimed=claimed, unexpected=unexpected)
            self.log(summary)
            if unexpected or not claimed:
                if not self.stopped:
                    self.diagnostic("daily_incomplete", summary, details={
                        "mode": self.mode, "score": score, "allow_energy": allow_energy,
                        "energy_exhausted": self.energy_exhausted,
                        "realm_preceded": self.mode == "zhaoxi" and run_state.realm_preceded_zhaoxi(),
                        "scans": self.scans, "events": self.events})
                return False
            return True

        try:
            completed = steps()
        except TaskStopped:
            raise
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, cv2.error) as error:
            reason = str(error).rstrip("。. ")
            self.log(f"{self.title}停止：{reason}。")
            if not self.stopped:
                self.diagnostic("daily_tasks", str(error), details={"mode": self.mode})
            completed = False
        finally:
            self.handoff_page, self.handoff_ok = self.finish(f"MaaNikki_{self.prefix}") if not self.stopped else (None, False)
            self.return_main_ok = self.handoff_ok and self.handoff_page == "main"
            if not self.handoff_ok:
                run_state.clear(self)
                self.deferred = False
            try:
                self.save_report(score)
            except (OSError, ValueError):
                pass
        return bool(completed and self.handoff_ok)

    def review_after_energy(self, pending, *, realm_ok=True):
        """Settle the score, optionally completing the one explicitly deferred wish."""
        self.phase = "after_energy"
        self.events, self.scans = pending.events, pending.scans
        self.unexpected_unavailable = list(getattr(pending, "unexpected_unavailable", []))
        score = None

        def steps():
            nonlocal score
            session = self._active_hud_session()
            if session is not None:
                session.set_stage_label("朝夕心愿复核")
            self.log("本轮幻境已处理，复核待补的朝夕心愿积分和奖励。")
            if not self.open_score_page():
                return False
            score = self.score()
            if score is None:
                self.log("无法可靠读取朝夕心愿积分，本次未继续执行任务。")
                return False
            self.events.append({"type": "after_energy_review", "source_task_id": pending.source_task_id,
                                "before_score": pending.score, "actual_score": score,
                                "energy_remaining_before": pending.energy_remaining})
            if score < 500 and pending.upgrade_card and realm_ok:
                # Re-read only the saved wish, as another action may already
                # have completed it without reaching 500 total points.
                layout = parameters(self.context, "MaaNikki_Zhaoxi_DailyLayout")
                slot = pending.upgrade_card.slot
                center = layout["card_centers"][slot]
                if not self.action("Click", target=center) or not self.pause(.12):
                    return False
                result = self.read_card(slot, center, layout["detail_roi"])
                if result is None:
                    return False
                card, finished = result
                if not card.rule or card.rule.key != "upgrade":
                    self.log("朝夕心愿任务已变化，本次结束复核。")
                    return False
                if not finished:
                    self.free_batch([card], score)
                    score = self.check_group()
                    if score is None:
                        return False
            claimed = self.claim()
            if score == 500:
                self.log("朝夕心愿已完成 500 分，奖励处理结束。" if claimed else
                         "朝夕心愿已达 500 分，但奖励未能确认领取。")
                return claimed
            unexpected = not realm_ok or self.has_unexpected_failure()
            if unexpected or not claimed:
                summary = (f"清活跃能量后朝夕心愿实际 {score}/500，且奖励未能确认领取。" if not claimed else
                           f"清活跃能量后朝夕心愿实际 {score}/500，未达标；存在未完成的自动步骤。")
                self.log(summary)
                if not self.stopped:
                    self.diagnostic("daily_incomplete", summary, details={
                        "mode": self.mode, "phase": self.phase, "score": score,
                        "scans": self.scans, "events": self.events})
                return False
            self.log(f"清活跃能量后朝夕心愿当前 {score}/500，已领取已解锁奖励；剩余心愿需手动完成。")
            return True

        try:
            completed = steps()
        finally:
            self.handoff_page, self.handoff_ok = self.finish("MaaNikki_RealmChallenge") if not self.stopped else (None, False)
            self.return_main_ok = self.handoff_ok and self.handoff_page == "main"
            try:
                self.save_report(score)
            except (OSError, ValueError):
                pass
        return bool(completed and self.handoff_ok)


@agent_action("nikki.collect_starlight_crystals")
class CollectStarlightCrystalsAction(CustomAction):
    def run(self, context, argv) -> bool:
        runtime = Executors(context)
        completed = False
        try:
            options = parse_custom_param(argv.custom_action_param)
            results = []
            if options.get("route") is True:
                runtime.log("开始跑图收集星光结晶。", detail=True)
                card = classify("xinghai", "收集10个星光结晶", -1)
                results.append(bool(runtime.crystals("xinghai", card)))
            if options.get("tree") is True and not runtime.stopped:
                from daily.crystal_tree import CrystalTree
                from daily.runtime import RESOURCE
                # Recover a known page before an independent second subtask.
                drain_storage = bool(options.get("drain_storage"))
                results.append(bool(runtime.main() and CrystalTree(runtime, RESOURCE).collect(drain_storage=drain_storage)))
            completed = bool(results and all(results) and not runtime.stopped)
            if not results and not runtime.stopped:
                runtime.log("未选择星光结晶收集项目。")
            if completed:
                runtime.log("所选星光结晶收集项目已完成。", detail=True)
        except TaskStopped:
            raise
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, cv2.error) as error:
            runtime.log(f"星光结晶收集未完成：{str(error).rstrip('。. ')}。")
        finally:
            if not runtime.stopped and not runtime.finish("MaaNikki_CollectStarlightCrystals")[1]:
                runtime.log("星光结晶收集后未能恢复任务衔接页面。")
                completed = False
        return completed


@agent_action("nikki.daily_tasks")
class DailyTasksAction(CustomAction):
    def run(self, context, argv) -> bool:
        options = parse_custom_param(argv.custom_action_param)
        mode = options.get("mode")
        if mode not in ("zhaoxi", "xinghai"):
            return False
        run = DailyRun(context, mode, argv.task_detail.task_id)
        result = run.run_daily()
        return bool(result and not run.stopped)


@agent_action("nikki.daily_fail")
class DailyFailAction(CustomAction):
    def run(self, context, argv) -> bool:
        return False


@agent_action("nikki.daily_config")
class DailyConfigAction(CustomAction):
    """Configuration-only nodes retain their typed custom parameters."""
    def run(self, context, argv) -> bool:
        return True
