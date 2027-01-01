"""Summit challenge flow."""
from __future__ import annotations

from task_control import task_time as time
import re
import cv2
import numpy as np

from account_state import period_key
from client_config import node_action_params as parameters
from .modal_handlers import step_dismiss_reward_input
from .runtime import Runtime
from .settings import ROOT
from adventure_report import try_record_adventure_entry

SUMMIT_STAGE_LABEL_ROI = [220, 220, 960, 220]
SUMMIT_FIRST_DOOR_ROI = [310, 390, 110, 120]
# v3.0 奇想日历 right-aligns 巅峰赛 X/24 up to x≈1152 (inside the x≈1161–1168 card border).
CALENDAR_PROGRESS_ROI = [1029, 315, 131, 33]
# Padded search box around the stage-detail 开始挑战 button (nominal [938, 591, 149, 37])
# so slight layout shifts or regional theme changes in v3.0 drawers still match.
START_CHALLENGE_ROI = [900, 560, 230, 100]
CONTINUE_PROMPT_ROI = [1020, 650, 260, 70]

# Verified on 1280x720 晶石兑换 modal captures.
SHOP_BALANCE_ROI = [1130, 10, 140, 45]
SHOP_MODAL_TITLE_ROI = [580, 125, 120, 48]
SHOP_MODAL_UNIT_ROI = [510, 450, 110, 38]
SHOP_MODAL_LIMIT_ROI = [700, 365, 195, 38]
SHOP_MODAL_QTY_ROI = [750, 266, 95, 36]
SHOP_MODAL_TOTAL_ROI = [765, 446, 150, 42]
SHOP_MODAL_FIELDS_ROI = [500, 255, 430, 240]
SHOP_MODAL_MIN_BOX = [678, 271, 28, 28]
SHOP_MODAL_MINUS_BOX = [717, 271, 28, 28]
SHOP_MODAL_PLUS_BOX = [849, 271, 28, 28]


def _parse_int(text):
    match = re.search(r"\d+", (text or "").replace(",", "").replace("，", ""))
    return int(match.group(0)) if match else None


def _resolve_unit_price(unit_price, total_cost, qty):
    """Drop a currency icon that OCR read as one leading digit of the unit price.

    The icon sits right next to the number, so 120 can come back as 4120. The
    modal also shows the quantity and the total, which settle the real price.
    """
    if not unit_price or not total_cost or not qty or total_cost % qty:
        return unit_price
    actual = total_cost // qty
    return actual if str(unit_price)[1:] == str(actual) else unit_price


def _parse_ratio(text):
    match = re.search(r"(\d+)\s*[/／]\s*(\d+)", text or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _has_icon_digit_prefix(corrupted, clean):
    """Return True when `corrupted` prepends leading icon-misread digit(s) onto `clean`."""
    return (
        corrupted is not None
        and clean is not None
        and corrupted > clean > 0
        and str(corrupted).endswith(str(clean))
    )


def _strip_currency_icon_roi(image, roi):
    """Return a sub-ROI shifted past any left-side cyan-blue crystal currency icon.

    At 720p, PP-OCR merges the triangular Summit shard icon (`◢`) with adjacent
    price or balance digits as a leading `4` (e.g. `<icon> 120` -> `4120`). Warm
    modal surfaces and brown/white/red digits never carry strong blue dominance
    (`B >= 130` and `B - R >= 20`), whereas the shard icon forms a compact
    (`<= 30px`) blue-dominant column cluster immediately to the left of the digits.
    """
    if image is None or not hasattr(image, "shape") or len(image.shape) < 3:
        return list(roi)
    x, y, w, h = [int(v) for v in roi]
    ih, iw = image.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(iw, x + w), min(ih, y + h)
    cw, ch = x1 - x0, y1 - y0
    if cw < 24 or ch < 8:
        return [x0, y0, max(1, cw), max(1, ch)]
    crop = image[y0:y1, x0:x1]
    b = crop[:, :, 0].astype(np.int16)
    r = crop[:, :, 2].astype(np.int16)
    blue_col_counts = ((b >= 130) & ((b - r) >= 20)).sum(axis=0)
    valid_cols = np.where(blue_col_counts >= 2)[0]
    valid_cols = valid_cols[valid_cols < cw - 16]
    if valid_cols.size == 0:
        return [x0, y0, cw, ch]
    start_col = int(valid_cols[0])
    if start_col > int(cw * 0.65):
        return [x0, y0, cw, ch]
    end_col = start_col
    for col in valid_cols[1:]:
        col_i = int(col)
        if col_i - end_col <= 8 and col_i - start_col <= 30:
            end_col = col_i
        else:
            break
    if int(blue_col_counts[start_col:end_col + 1].sum()) < 4:
        return [x0, y0, cw, ch]
    cut = min(cw - 14, end_col + 4)
    return [x0 + cut, y0, cw - cut, ch]


def _reconcile_shop_modal_numbers(unit_price, total_cost, qty, remaining, *, known_unit_price=None):
    """Cross-check modal unit price, total cost, and quantity using `total == unit * qty`."""
    if known_unit_price is not None and known_unit_price > 0:
        if unit_price is None or _has_icon_digit_prefix(unit_price, known_unit_price):
            unit_price = known_unit_price

    if qty is not None and (qty <= 0 or (remaining is not None and remaining > 0 and qty > remaining)):
        qty = None

    if qty is not None:
        if total_cost is not None and total_cost > 0 and total_cost % qty == 0:
            inferred_unit = total_cost // qty
            if unit_price is None or _has_icon_digit_prefix(unit_price, inferred_unit):
                unit_price = inferred_unit
        if unit_price is not None and unit_price > 0:
            expected_total = unit_price * qty
            if total_cost is None or _has_icon_digit_prefix(total_cost, expected_total):
                total_cost = expected_total
    else:
        if _has_icon_digit_prefix(unit_price, total_cost):
            unit_price = total_cost
            qty = 1
        elif _has_icon_digit_prefix(total_cost, unit_price):
            total_cost = unit_price
            qty = 1
        elif (
            total_cost is not None
            and unit_price is not None
            and unit_price > 0
            and total_cost > 0
            and total_cost % unit_price == 0
        ):
            inferred_qty = total_cost // unit_price
            if inferred_qty >= 1 and (remaining is None or remaining <= 0 or inferred_qty <= remaining):
                qty = inferred_qty

    return unit_price, total_cost, qty


def count_stage_stars(frame, label_box):
    """Count lit gold stars directly beneath a Summit stage label (`第N场`)."""
    if frame is None or not label_box or len(label_box) != 4:
        return None
    bx, by, bw, bh = [int(v) for v in label_box]
    x0 = max(0, bx - 6)
    y0 = max(0, by + bh + 1)
    x1 = min(frame.shape[1], bx + bw + 6)
    y1 = min(frame.shape[0], y0 + 21)
    strip = frame[y0:y1, x0:x1]
    if strip.size == 0 or strip.shape[1] < 12:
        return None
    hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV)
    gold = cv2.inRange(hsv, np.array([12, 40, 190], np.uint8), np.array([42, 255, 255], np.uint8))
    sw = gold.shape[1]
    return sum(
        1 for idx in range(3)
        if cv2.countNonZero(gold[:, (idx * sw) // 3:((idx + 1) * sw) // 3]) >= 10
    )


def summit_door_order(visible_doors, *, quick_reward=False, current_stars=None):
    """Order visible Summit portal slots (1=left, 2=center, 3=right) to click.

    - Post quick-reward views center the first remaining stage on slot 2.
    - 0-star runs (or visible 0-star 第1场 with no 3rd portal) only unlock slot 1.
    - End-of-carousel 2-door views (e.g. 第7场/第8场, no slot 3) prioritize doors
      with fewer than 3 lit stars so an unfinished 第7场 is chosen over maxed 第8场.
    """
    if quick_reward:
        return [2, 1, 3]
    stage1 = visible_doors.get(1)
    if current_stars == 0 or (
        stage1 is not None and stage1[0] == 1 and (stage1[1] or 0) == 0 and 3 not in visible_doors
    ):
        return [1, 2, 3]
    if visible_doors and 3 not in visible_doors:
        unfinished = [
            slot for slot in (2, 1)
            if slot in visible_doors
            and visible_doors[slot][1] is not None
            and visible_doors[slot][1] < 3
        ]
        remaining = [slot for slot in (2, 1) if slot in visible_doors and slot not in unfinished]
        return unfinished + remaining
    return [3, 2, 1]


def parse_progress(raw):
    # OCR can attach the decorative star to the number (e.g. "*21/24").
    matches = re.findall(r"(?<!\d)(\d+)\s*[/／]\s*(\d+)(?!\d)", raw)
    if len(matches) != 1:
        return None
    current, total = map(int, matches[0])
    return (current, total) if 0 <= current <= total == 24 else None


class Crown(Runtime):
    def __init__(self, context):
        super().__init__(context)
        self.report_reward_claimed = False
        self._escaped_blocked_scene = False

    def require(self, result, message):
        if not result:
            raise RuntimeError(message)
        return result

    def asset(self, name, **overrides):
        options = {"threshold": .98}
        if name in ("IconSkipDialog", "IconTalkFeature", "IconClickSkip", "IconSkip"):
            options["gray"] = (210, 255)
            options["threshold"] = {"IconSkipDialog": .73, "IconTalkFeature": .75,
                                    "IconClickSkip": .8, "IconSkip": .73}[name]
        if name == "IconTalkFeature":
            options["roi"] = self.ui.roi("AreaPickup")
            options["scale"] = 2/3
        elif name == "ButtonMiraCrownRank":
            options.update(roi=[280, 0, 720, 70], threshold=.8, method=cv2.TM_CCOEFF_NORMED)
        elif name == "ButtonMiraCrownSkipAll":
            options.update(threshold=.8, color=([20, 20, 180], [30, 100, 255]))
        elif name == "ButtonMiraCrownShop":
            options.update(roi=[70, 450, 62, 62], threshold=.82, method=cv2.TM_CCOEFF_NORMED)
        elif name == "ButtonMiraCrownAward":
            options.update(roi=[70, 528, 62, 62], threshold=.82, method=cv2.TM_CCOEFF_NORMED)
        elif name == "ButtonMiraCrownStartChallenge":
            options.update(roi=START_CHALLENGE_ROI, threshold=.8, method=cv2.TM_CCOEFF_NORMED)
        options.update(overrides)
        return self.ui.asset(name, **options)

    def wait_asset(self, name, attempts=3, click=False):
        def visible():
            return self.asset(name)
        visible.__name__ = name
        if not self.ui.wait_page(visible, seconds=attempts):
            return False
        if not click:
            return True
        box = self.asset(name)
        return bool(box and self.action("Click", target=box))

    def area_click(self, name):
        return self.action("Click", target=self.ui.roi(name))

    def dialogue_visible(self):
        with self.observe():
            return bool(self.asset("IconSkipDialog") or self.text(
                self.ui.roi("IconSkipDialog"), r"跳过$"))

    def skip_dialogue(self):
        # Confirm absence twice: a transition frame can temporarily hide the prompt.
        while not self.stopped:
            if not self.pause(.5):
                return False
            if not self.dialogue_visible():
                if not self.pause(.5):
                    return False
                if not self.dialogue_visible():
                    return True
            if not self.key("interact", 0):
                return False
        return False

    SCORE_DETAIL_TITLE_ROI = [520, 88, 240, 62]
    SCORE_DETAIL_EXIT_ROI = [520, 515, 240, 78]

    def score_detail_exit_box(self):
        """Detect the failed-stage 评分详情 modal sitting over the result overlay."""
        with self.observe():
            if not self.text(self.SCORE_DETAIL_TITLE_ROI, r"评分详情"):
                return None
            result = self.recognize("MaaNikki_Daily_OCR", {
                "roi": self.SCORE_DETAIL_EXIT_ROI, "expected": r"^退出$"})
            return list(result.box) if result and result.hit else None

    def dismiss_score_detail(self):
        exit_box = self.score_detail_exit_box()
        if not exit_box:
            return False
        if not self.action("Click", target=exit_box):
            return False
        return bool(self.ui.wait_page(lambda: not self.score_detail_exit_box(), seconds=5, allow_reward=True))

    def continue_prompt_visible(self):
        """Detect the bottom-right 'F / 左键 空白区域继续' prompt on v3.0 result screens."""
        with self.observe():
            if self.hit("MaaNikki_MainDetected") or self.dialogue_visible():
                return False
            return bool(
                self.asset("IconClickSkip")
                or self.text(CONTINUE_PROMPT_ROI, r"空白区域继续|点击.*继续|轻触.*继续")
            )

    def reward_popup(self):
        def visible():
            with self.observe():
                return bool(
                    self.score_detail_exit_box()
                    or self.hit("MaaNikki_RewardOverlayReady")
                    or self.continue_prompt_visible()
                )

        if not self.ui.wait_page(visible, seconds=3, allow_reward=True):
            return False
        if self.score_detail_exit_box():
            if not self.dismiss_score_detail():
                return False
            if not self.ui.wait_page(visible, seconds=2, allow_reward=True):
                return True
        if self.hit("MaaNikki_RewardOverlayReady"):
            # A challenge reward returns to arena dialogue, while an entry
            # reward returns to the lobby. Confirm dismissal, not its parent.
            return self.ui.dismiss_reward(include_title=True) is True
        if not self.pause(1):
            return False
        for attempt in range(4):
            if self.stopped:
                return False
            if self.score_detail_exit_box():
                if not self.dismiss_score_detail():
                    return False
                if not self.ui.wait_page(visible, seconds=2, allow_reward=True):
                    return True
                continue
            if self.hit("MaaNikki_RewardOverlayReady"):
                return self.ui.dismiss_reward(include_title=True) is True
            # Alternate skip key with blank-area click so rebound interact keys still dismiss.
            if not step_dismiss_reward_input(self, attempt, pause_seconds=0, blank_click_after=0):
                return False
            if self.ui.wait_page(lambda: not visible(), seconds=2.5, allow_reward=True):
                return True
        return False

    def _ocr_roi_rows(self, roi, *, image=None):
        """Run a single OCR pass over `roi` and return [(text, [x, y, w, h])] rows."""
        res = self.recognize("MaaNikki_Daily_OCR", {"roi": roi, "expected": ".+"}, image=image)
        if not res or not res.hit:
            return []
        raw_rows = (
            getattr(res, "filtered_results", None)
            or getattr(res, "all_results", None)
            or ([res.best_result] if getattr(res, "best_result", None) is not None else [])
        )
        rows = []
        for item in raw_rows:
            if item is None:
                continue
            text = str(getattr(item, "text", "") or "").strip()
            raw_box = getattr(item, "box", None)
            if not text or raw_box is None:
                continue
            try:
                coords = [int(v) for v in raw_box]
            except (TypeError, ValueError):
                continue
            if len(coords) < 4:
                continue
            rows.append((text, coords[:4]))
        return rows

    @staticmethod
    def _match_row_box(rows, pattern):
        regex = re.compile(pattern) if isinstance(pattern, str) else pattern
        for text, box in rows:
            if regex.search(text):
                return list(box)
        return None

    def challenge_transition(self, *, result_dismissed=False):
        """Follow arena rewards and dialogue until a positive next-state signal."""
        # Use the arena's existing 60-second transition budget. A missing
        # dialogue option is an unknown state, not evidence of completion.
        deadline, dialogue_seen = time.monotonic()+60, False
        leave_requested, leave_clicks, exit_presses, last_leave_at = False, 0, 0, 0.0
        arena_idle_since, arena_idle_frames = None, 0
        roi = self.ui.roi("AreaDialogSelection")
        dialog_roi = self.ui.roi("AreaDialog")

        def click_choice(box):
            self.require(self.action("Click", target=box), "未能选择继续挑战")
            return "challenge"

        def in_dungeon():
            return bool(self.asset(
                "IconDungeonFeature", threshold=.9, gray=(230, 255), method=cv2.TM_CCORR_NORMED
            ))

        def world_ready():
            with self.observe():
                return (not self.hit("MaaNikki_RewardOverlayReady")
                        and not self.dialogue_visible()
                        and not self.text(roi, r"继续挑战|开始挑战|离开赛场")
                        and not in_dungeon()
                        and self.hit("MaaNikki_MainDetected"))

        def leave_confirm_box():
            box = self.asset("ButtonDungeonQuitOK", threshold=.75, method=cv2.TM_CCOEFF_NORMED)
            if box:
                return box
            # Single merged OCR pass on AreaDialog for both prompt text and confirm button.
            dialog_rows = self._ocr_roi_rows(dialog_roi)
            if not any(re.search(r"离开|退出", t) for t, _ in dialog_rows):
                return None
            return self._match_row_box(dialog_rows, r"^(?:确认|确定)$")

        while not self.stopped and time.monotonic() < deadline:
            with self.observe(fresh=True):
                score_detail = bool(self.score_detail_exit_box())
                reward = score_detail or bool(
                    self.hit("MaaNikki_RewardOverlayReady") or self.continue_prompt_visible()
                )
                # Single OCR pass over AreaDialogSelection instead of up to 3 separate OCR calls.
                option_rows = [] if reward else self._ocr_roi_rows(roi)
                choice = self._match_row_box(option_rows, r"继续挑战|开始挑战")
                dialogue = not (reward or choice) and self.dialogue_visible()
                confirm_box = (leave_confirm_box()
                               if leave_requested and not (reward or choice or dialogue)
                               else None)
                leave = (None if (reward or choice or dialogue or confirm_box)
                         else self._match_row_box(option_rows, r"离开赛场"))
                rechallenge = bool(leave and not (dialogue_seen or result_dismissed)
                                   and self._match_row_box(option_rows, r"重新挑战"))
                settled = not (reward or choice or leave or confirm_box or dialogue)
                summit = settled and self.hit("MaaNikki_Crown_SummitReady")
                main_visible = bool(
                    settled and not summit
                    and (dialogue_seen or result_dismissed or leave_requested)
                    and self.hit("MaaNikki_MainDetected")
                )
                dungeon_visible = main_visible and in_dungeon()
                world = main_visible and not dungeon_visible
                # After the final stage (or a failed stage), dismissing the result
                # overlay can return Nikki to free control inside the arena without
                # auto-opening a leave dialogue. Require sustained idle frames before
                # pressing exit (BACKSPACE) so a brief HUD flash never aborts early.
                arena_idle = main_visible and dungeon_visible
            if not arena_idle:
                arena_idle_since = None
                arena_idle_frames = 0
            else:
                if arena_idle_since is None:
                    arena_idle_since = time.monotonic()
                arena_idle_frames += 1
            if reward:
                self.require(self.reward_popup(), "未能关闭本关挑战奖励")
                result_dismissed = True
            elif choice:
                return click_choice(choice)
            elif dialogue:
                dialogue_seen = True
                self.require(self.key("skip", .5), "未能继续赛场对话")
            elif confirm_box:
                self.require(self.action("Click", target=confirm_box), "未能确认离开赛场")
                deadline = max(deadline, time.monotonic()+30)
            elif (leave and (dialogue_seen or result_dismissed or rechallenge)
                  and leave_clicks < 2 and time.monotonic()-last_leave_at >= 2.0):
                # Confirm on a stabilized frame so an unfinished choice list cannot
                # trigger an early exit when 继续挑战/开始挑战 is still fading in.
                if not self.pause(.4):
                    break
                with self.observe(fresh=True):
                    if self.hit("MaaNikki_RewardOverlayReady") or self.continue_prompt_visible():
                        continue
                    recheck_rows = self._ocr_roi_rows(roi)
                    recheck_choice = self._match_row_box(recheck_rows, r"继续挑战|开始挑战")
                    recheck_leave = (None if (recheck_choice or self.dialogue_visible())
                                     else self._match_row_box(recheck_rows, r"离开赛场"))
                if recheck_choice:
                    return click_choice(recheck_choice)
                if recheck_leave:
                    if not leave_requested:
                        self.log("本轮赛场挑战已无下一关选项，选择离开赛场领取嘉奖。", detail=True)
                        deadline = max(deadline, time.monotonic()+30)
                    leave_requested = True
                    leave_clicks += 1
                    last_leave_at = time.monotonic()
                    self.require(self.action("Click", target=recheck_leave), "未能选择离开赛场")
            elif (arena_idle and arena_idle_since is not None
                  and arena_idle_frames >= 4
                  and time.monotonic() - arena_idle_since >= 3.0
                  and exit_presses < 2 and time.monotonic() - last_leave_at >= 2.0):
                if not leave_requested:
                    self.log("赛场已恢复自由控制且无后续挑战对话，正在退出赛场领取嘉奖。", detail=True)
                deadline = max(deadline, time.monotonic()+30)
                leave_requested = True
                exit_presses += 1
                last_leave_at = time.monotonic()
                arena_idle_since = None
                arena_idle_frames = 0
                self.require(self.key("exit", 0), "未能退出赛场")
            elif summit and self.ui.wait_page("MaaNikki_Crown_SummitReady"):
                return "rewards"
            elif world and self.ui.wait_page(world_ready, seconds=2):
                return "rewards"
            elif not self.pause(.25):
                break
        if self.stopped:
            return "stopped"
        self.diagnostic("crown_challenge_transition", "未能确认继续挑战选项或挑战结束页面")
        raise RuntimeError("等待赛场奖励与对话结束超时")

    def challenge_talk_visible(self):
        # Prompt text can be readable before the old white-letter template
        # matches its fade-in. Restrict OCR to complete interaction labels.
        with self.observe(fresh=True):
            return bool(self.asset("IconTalkFeature") or self.text(
                self.ui.roi("AreaPickup"), r"^(?:开始挑战|继续挑战|对话)$"))

    def start_challenge_dialogue(self):
        self.log("正在等待巅峰赛入场过渡结束，再向前靠近挑战交互点。", detail=True)
        walked = 0.0
        deadline = time.monotonic() + 60
        controls_ready_since = None
        waiting = True
        while not self.stopped and time.monotonic() < deadline:
            # Stop on the first image or text candidate and confirm while
            # stationary, including after the final movement step.
            if self.challenge_talk_visible():
                self.log(f"检测到挑战交互提示，累计向前移动 {walked:.2f} 秒，原地确认。", detail=True)
                if self.ui.wait_page(self.challenge_talk_visible, seconds=1.5):
                    self.log(f"已确认挑战对话按钮，累计向前移动 {walked:.2f} 秒，开始交互。", detail=True)
                    self.require(self.key("interact", 0), "未能开始挑战对话")
                    return
            if walked >= 12:
                break
            # The HUD can briefly appear before the arena entrance animation,
            # then disappear for over five seconds. Require sustained controls
            # before walking, and wait through later fades within this deadline.
            if not self.hit("MaaNikki_MainDetected"):
                controls_ready_since = None
                if not waiting:
                    self.log("赛场界面正在过渡，暂停移动并等待控制恢复。", detail=True)
                    waiting = True
                self.require(self.pause(.25), "挑战已停止")
                continue
            if controls_ready_since is None:
                controls_ready_since = time.monotonic()
            if time.monotonic() - controls_ready_since < 1.5:
                self.require(self.pause(.25), "挑战已停止")
                continue
            if waiting:
                self.log("已持续确认赛场界面，开始向前靠近挑战交互点。", detail=True)
                waiting = False
            self.require(self.hold("forward", .25) and self.pause(.25), "前往挑战对话失败")
            walked += .25
        self.require(not self.stopped, "挑战已停止")
        if walked < 12:
            raise RuntimeError(f"等待赛场控制恢复或靠近交互点超时，累计向前移动 {walked:.2f} 秒")
        raise RuntimeError(f"累计向前移动 {walked:.2f} 秒后仍未找到挑战对话按钮")

    def open_crown(self):
        if not self.ui.find_menu_entry(node="MaaNikki_Crown_Open", scroll=True):
            if not self._escaped_blocked_scene and self.hit("MaaNikki_MenuReady"):
                self._escaped_blocked_scene = True
                self.log("当前场景无法直接进入奇迹之冠，正在传送到星海无界枢纽后重试。")
                from .starsea import HUB, Starsea
                travel = Starsea(self, self.ui.resource)
                try:
                    teleporter = travel.teleporter()
                    teleporter._in_home = True
                    teleporter.transport(HUB)
                finally:
                    travel.report("crown_escape_scene")
                if not self.ui.find_menu_entry(node="MaaNikki_Crown_Open", scroll=True):
                    return False
            else:
                return False
        if self.hit("MaaNikki_Crown_ModeReady"):
            self.log("已进入奇迹之冠玩法选择页，正在选择搭配赛。", detail=True)
            # The label identifies the mode; the arena above it receives the
            # click. Keep the pointer there while the entrance animates.
            with self.ui.preserve_cursor():
                return self.ui.enter_page(
                    lambda: self.click_template("MaaNikki_Crown_MatchOpen", attempts=1,
                                                wait_seconds=0, verify=False),
                    "MaaNikki_Crown_MatchReady", source="MaaNikki_Crown_ModeReady",
                    recover=lambda: self.ui.find_menu_entry(node="MaaNikki_Crown_Open", scroll=True),
                    seconds=10)
        return self.hit("MaaNikki_Crown_MatchReady")

    def settle_summit_entry(self):
        if self.hit("MaaNikki_Crown_ReportReady"):
            self.log("检测到巅峰赛速报，正在领取奖励并等待奖励动画。", detail=True)
            # Claim once. A missing reward layer must stop this entrance rather
            # than recover through the menu and submit another claim.
            self.require(self.click_template("MaaNikki_Crown_ReportClaim", attempts=1,
                                              wait_seconds=1),
                         "领取速报奖励后未能确认奖励弹层")
            self.report_reward_claimed = True
        if self.hit("MaaNikki_Crown_EntryRewardReady"):
            self.log("已确认速报奖励，正在关闭奖励弹层。", detail=True)
            self.require(self.ui.dismiss_reward(include_title=True) is True,
                         "未能关闭速报奖励弹层并返回巅峰赛页面")
            self.report_reward_claimed = True
        return self.ui.wait_page("MaaNikki_Crown_SummitReady", seconds=10)

    def open_summit(self):
        if (self.hit("MaaNikki_Crown_SummitArrivalReady")
                and self.ui.wait_page("MaaNikki_Crown_SummitArrivalReady")):
            return self.settle_summit_entry()
        if not self.open_crown():
            return False
        if (self.hit("MaaNikki_Crown_SummitArrivalReady")
                and self.ui.wait_page("MaaNikki_Crown_SummitArrivalReady")):
            return self.settle_summit_entry()
        def enter_summit():
            # Regional Match pages share the top tab bar whose tab count grows
            # with unlocked regions (e.g. 2/3/4 tabs across 1.0/2.0/3.0), so
            # locate the unselected Summit crown tab dynamically across the bar.
            if self.hit("MaaNikki_Crown_MatchTitle"):
                return self.click_template("MaaNikki_Crown_SummitTab", attempts=1,
                                           wait_seconds=0, verify=False)
            return self.area_click("AreaMiraCrownEntrance")
        if not self.ui.enter_page(enter_summit,
            "MaaNikki_Crown_SummitArrivalReady", source="MaaNikki_Crown_PageReady",
            recover=self.open_crown):
            return False
        if not self.settle_summit_entry():
            return False
        return True

    def visible_summit_doors(self, frame=None):
        """Read visible Summit stage labels (`第N场`) and their lit star counts by slot."""
        image = self.capture() if frame is None else frame
        if image is None:
            return {}
        result = self.recognize(
            "MaaNikki_Daily_OCR",
            {"roi": SUMMIT_STAGE_LABEL_ROI, "expected": r"第\s*[1-8]\s*场", "threshold": 0.5},
            image=image,
        )
        if not result or not result.hit:
            return {}
        rows = getattr(result, "filtered_results", None) or [result.best_result]
        doors = {}
        for row in rows:
            box = list(getattr(row, "box", ()) or ())
            text = str(getattr(row, "text", "") or "")
            match = re.search(r"第\s*([1-8])\s*场", text)
            if len(box) != 4 or not match:
                continue
            cx = box[0] + box[2] / 2
            slot = 1 if cx < 560 else (2 if cx < 920 else 3)
            doors[slot] = (int(match.group(1)), count_stage_stars(image, box))
        return doors

    def click_summit_door(self, slot):
        if slot == 1:
            return self.action("Click", target=SUMMIT_FIRST_DOOR_ROI)
        if slot == 2:
            return self.area_click("AreaMiraCrownSecondDoor")
        return self.area_click("AreaMiraCrownThirdDoor")

    def start_challenge_box(self):
        """Locate the stage-detail 开始挑战 button via padded template match or OCR fallback."""
        with self.observe():
            box = self.asset("ButtonMiraCrownStartChallenge")
            if box:
                return box
            result = self.recognize("MaaNikki_Daily_OCR", {
                "roi": START_CHALLENGE_ROI, "expected": r"^开始挑战$"})
            return list(result.box) if result and result.hit else None

    def challenge(self, current_stars=None):
        self.log("正在进入奇迹之冠巅峰赛。", detail=True)
        self.require(self.open_summit(), "未能进入巅峰赛")
        quick_reward = self.report_reward_claimed
        if not quick_reward:
            quick_reward = self.wait_asset("ButtonMiraCrownQuickReward", click=True)
        if quick_reward and not self.report_reward_claimed:
            self.require(self.pause(5), "挑战已停止")
            self.reward_popup()
            self.ui.wait_page("MaaNikki_Crown_SummitReady", seconds=5)
        def start_visible():
            return self.start_challenge_box()
        def click_start_challenge():
            if not self.ui.wait_page(start_visible, seconds=3):
                return False
            box = self.start_challenge_box()
            return bool(box and self.action("Click", target=box))
        def choose_door():
            visible = self.visible_summit_doors()
            candidates = summit_door_order(
                visible, quick_reward=quick_reward, current_stars=current_stars
            )
            for index, slot in enumerate(candidates):
                if self.stopped:
                    return False
                if not self.ui.page_matches("MaaNikki_Crown_SummitReady"):
                    if not self.open_summit():
                        return False
                if not self.click_summit_door(slot):
                    continue
                if self.ui.wait_page(start_visible, seconds=4):
                    return True
                if self.stopped:
                    return False
                if index + 1 < len(candidates) and self.ui.page_matches("MaaNikki_Crown_SummitReady"):
                    self.log(f"巅峰赛第 {slot} 个入口未弹出开始挑战，尝试其余入口。", detail=True)
                    continue
                if not self.ui.page_matches("MaaNikki_Crown_SummitReady"):
                    if not self.open_summit():
                        return False
            return False
        if not choose_door():
            self.require(self.ui.wait_page("MaaNikki_Crown_SummitReady"), "未能确认巅峰赛挑战页面")
            self.log("当前入口没有可开始的挑战，本次结束。")
            # Preserve the early-finish branch; do not enter the reward/shop flow.
            return "finished"
        self.require(self.ui.enter_page(click_start_challenge,
            "MaaNikki_MainDetected", source=start_visible,
            recover=lambda: self.open_summit() and choose_door(), seconds=30), "未进入巅峰赛内部")
        self.start_challenge_dialogue()

        result_dismissed = False
        while not self.stopped:
            state = self.challenge_transition(result_dismissed=result_dismissed)
            if state != "challenge":
                return state
            result_dismissed = False
            self.require(self.skip_dialogue(), "挑战已停止")
            self.wait_asset("ButtonMiraCrownNextStep")
            self.pause(1)
            self.log("正在使用推荐搭配完成本关挑战。", detail=True)
            self.require(self.ui.find(roi=self.ui.roi("AreaMiraCrownAutoMatchButton"),
                                      text="推荐搭配", scroll=False), "未找到推荐搭配按钮")
            self.pause(5)
            self.require(self.wait_asset("ButtonMiraCrownNextStep", click=True), "未找到下一步按钮")
            self.require(self.wait_asset("ButtonMiraCrownConfirmMatch", click=True), "未找到确认搭配按钮")
            dismissed_skip = False
            confirm_retries = 0
            last_confirm_at = time.monotonic()
            deadline = time.monotonic() + 20
            while not self.stopped and time.monotonic() < deadline:
                with self.observe(fresh=True):
                    skip_box = self.asset("ButtonMiraCrownSkipAll")
                    reward_ready = False if skip_box else self.hit("MaaNikki_RewardOverlayReady")
                    continue_vis = False if (skip_box or reward_ready) else self.continue_prompt_visible()
                if skip_box:
                    self.action("Click", target=skip_box)
                    confirm_retries = 3
                    self.pause(0.35)
                    continue
                if reward_ready:
                    break
                if continue_vis:
                    self.key("interact", 0)
                    dismissed_skip = True
                    break
                # Recover if a single click on NextStep/ConfirmMatch was swallowed while
                # the dressing animation was still settling.
                if confirm_retries < 3 and time.monotonic() - last_confirm_at >= 1.8:
                    with self.observe(fresh=True):
                        retry_box = (
                            self.asset("ButtonMiraCrownConfirmMatch")
                            or self.asset("ButtonMiraCrownNextStep")
                        )
                    if retry_box and self.action("Click", target=retry_box):
                        confirm_retries += 1
                        last_confirm_at = time.monotonic()
                        deadline = max(deadline, time.monotonic() + 15)
                        self.log(f"检测到搭配确认按钮仍在画面中，补充点击确认（{confirm_retries}/3）。", detail=True)
                        continue
                self.pause(0.45)
            else:
                if not self.stopped:
                    self.key("interact", 0)
                    dismissed_skip = True
            self.pause(2)
            result_dismissed = self.reward_popup() or dismissed_skip
        return "stopped"

    def claim_awards(self, account, award):
        period = period_key("crown")
        stars, _ = self.read_progress(account, source="awards")
        # Claimable rewards are always at the top of the opened list.
        # Search the visible gift-button column without scrolling.
        gifts = [820, 230, 60, 290]
        deadline = time.monotonic()+60
        claimed = False

        def page_frame():
            with self.observe(fresh=True):
                frame = self.frame()
                self.require(frame is not None and self.ui.page_matches(award), "未能确认嘉奖列表")
                return frame

        while not self.stopped and time.monotonic() < deadline:
            frame = page_frame()
            # Compare the white gift glyph, not its pink button background.
            # Mean-centered correlation distinguishes the gift structure from
            # both the claimed checkmark and a similarly colored empty row.
            box = self.ui.asset("ButtonMiraCrownRewardGet", image=frame, roi=gifts,
                                color=([0, 0, 210], [180, 50, 255]),
                                method=cv2.TM_CCOEFF_NORMED)
            if box:
                self.require(self.action("Click", target=box), "未能点击嘉奖领取按钮")
                self.require(self.reward_popup(), "未能确认嘉奖领取结果")
                self.require(self.ui.wait_page(award), "领取后未能返回嘉奖列表")
                claimed = True
                continue
            if not self.stopped:
                account.record_crown_awards(stars, period=period)
                self.log("巅峰赛嘉奖已领取。" if claimed else "巅峰赛嘉奖已领完。")
            return
        if not self.stopped:
            self.diagnostic("crown_awards", "嘉奖列表领取超时")
            raise RuntimeError("等待嘉奖领取完成超时")

    def _close_shop_modal(self):
        for _ in range(3):
            if self.stopped:
                return
            with self.observe(fresh=True):
                if not self.text(SHOP_MODAL_TITLE_ROI, r"^兑换$") and not self.asset("ButtonMiraCrownShopMax"):
                    return
            self.key("menu", 0.35)

    def _read_currency_int(self, roi, *, image):
        clean_roi = _strip_currency_icon_roi(image, roi)
        value = _parse_int(self.text(clean_roi, image=image))
        if value is None and clean_roi != list(roi):
            value = _parse_int(self.text(roi, image=image))
        return value

    def _shop_confirm_disabled(self, frame=None):
        """Detect a greyed-out 确认 button on the exchange modal (selected total exceeds balance).

        Enabled golden 确认 buttons (`buttonmiracrownshopconfirm.png`) have warm gold background
        chroma (`R - B ~ +106`), whereas disabled insufficient-balance buttons render in neutral
        grey (`R - B` near 0).
        """
        image = self.capture() if frame is None else frame
        if image is None or getattr(image, "size", 0) == 0:
            return False
        x, y, w, h = [int(v) for v in self.ui.roi("ButtonMiraCrownShopConfirm")]
        ih, iw = image.shape[:2]
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(iw, x + w), min(ih, y + h)
        if x1 <= x0 or y1 <= y0:
            return False
        patch = image[y0:y1, x0:x1]
        bg = patch[patch[:, :, 0] < 215]
        sample = bg if bg.size > 0 else patch.reshape(-1, 3)
        mean_rb = float(sample[:, 2].mean() - sample[:, 0].mean())
        return mean_rb < 25.0

    def _read_shop_modal(self, frame=None, *, known_unit_price=None):
        image = self.capture() if frame is None else frame
        if image is None:
            return None
        balance = self._read_currency_int(SHOP_BALANCE_ROI, image=image)
        has_pixels = hasattr(image, "shape") and len(image.shape) >= 3
        # Read all 4 modal fields (QTY, LIMIT, UNIT, TOTAL) in one merged OCR pass
        # and dispatch by box center, stripping left-side crystal shard icons when present.
        rows = self._ocr_roi_rows(SHOP_MODAL_FIELDS_ROI, image=image)

        def _collect_field(sub_roi):
            rx, ry, rw, rh = sub_roi
            parts = []
            for text, box in rows:
                cx = box[0] + box[2] * 0.5
                cy = box[1] + box[3] * 0.5
                if rx - 6 <= cx <= rx + rw + 6 and ry - 6 <= cy <= ry + rh + 6:
                    parts.append((box[0], text))
            parts.sort(key=lambda item: item[0])
            return " ".join(t for _, t in parts)

        unit_price = None
        if has_pixels:
            clean_unit_roi = _strip_currency_icon_roi(image, SHOP_MODAL_UNIT_ROI)
            if clean_unit_roi != list(SHOP_MODAL_UNIT_ROI):
                unit_price = _parse_int(self.text(clean_unit_roi, image=image))
        if unit_price is None:
            unit_price = _parse_int(_collect_field(SHOP_MODAL_UNIT_ROI))
        if unit_price is None:
            unit_price = self._read_currency_int(SHOP_MODAL_UNIT_ROI, image=image)

        limit_ratio = _parse_ratio(_collect_field(SHOP_MODAL_LIMIT_ROI))
        if limit_ratio is None:
            limit_ratio = _parse_ratio(self.text(SHOP_MODAL_LIMIT_ROI, image=image))
        remaining = limit_ratio[0] if limit_ratio is not None else None

        total_cost = None
        if has_pixels:
            clean_total_roi = _strip_currency_icon_roi(image, SHOP_MODAL_TOTAL_ROI)
            if clean_total_roi != list(SHOP_MODAL_TOTAL_ROI):
                total_cost = _parse_int(self.text(clean_total_roi, image=image))
        if total_cost is None:
            total_cost = _parse_int(_collect_field(SHOP_MODAL_TOTAL_ROI))
        if total_cost is None:
            total_cost = self._read_currency_int(SHOP_MODAL_TOTAL_ROI, image=image)

        qty = _parse_int(_collect_field(SHOP_MODAL_QTY_ROI))
        if qty is None:
            qty = _parse_int(self.text(SHOP_MODAL_QTY_ROI, image=image))

        unit_price = _resolve_unit_price(unit_price, total_cost, qty)
        unit_price, total_cost, qty = _reconcile_shop_modal_numbers(
            unit_price,
            total_cost,
            qty,
            remaining,
            known_unit_price=known_unit_price,
        )
        return {
            "frame": image,
            "balance": balance,
            "unit_price": unit_price,
            "remaining": remaining,
            "total_cost": total_cost,
            "qty": qty,
        }

    def _adjust_shop_qty(
        self,
        desired,
        *,
        remaining=None,
        current_qty=1,
        at_max=False,
        known_unit_price=None,
    ):
        """Adjust exchange modal quantity to `desired` with bounded clicks and live verification."""
        if at_max:
            max_qty = current_qty if current_qty is not None else remaining
            if max_qty is not None and desired >= max_qty:
                pass
            elif max_qty is not None and 0 < max_qty - desired <= max(1, desired) and max_qty - desired <= 30:
                for _ in range(max_qty - desired):
                    if self.stopped or not self.action("Click", target=SHOP_MODAL_MINUS_BOX):
                        break
                    self.pause(0.15)
            else:
                if not self.action("Click", target=SHOP_MODAL_MIN_BOX):
                    return
                self.pause(0.2)
                for _ in range(min(30, max(0, desired - 1))):
                    if self.stopped or not self.action("Click", target=SHOP_MODAL_PLUS_BOX):
                        break
                    self.pause(0.15)
        elif remaining is not None and desired > remaining // 2 and remaining - desired <= 30:
            self.require(self.wait_asset("ButtonMiraCrownShopMax", click=True), "未找到最大数量按钮")
            self.pause(0.25)
            for _ in range(remaining - desired):
                if self.stopped or not self.action("Click", target=SHOP_MODAL_MINUS_BOX):
                    break
                self.pause(0.15)
        else:
            info = self._read_shop_modal(known_unit_price=known_unit_price)
            cur_qty = (
                info["qty"]
                if (info is not None and info["qty"] is not None)
                else (current_qty or 1)
            )
            if cur_qty > desired:
                if not self.action("Click", target=SHOP_MODAL_MIN_BOX):
                    return
                self.pause(0.2)
                cur_qty = 1
            for _ in range(min(30, max(0, desired - cur_qty))):
                if self.stopped or not self.action("Click", target=SHOP_MODAL_PLUS_BOX):
                    break
                self.pause(0.15)
        self.pause(0.25)
        for _ in range(6):
            check = self._read_shop_modal(known_unit_price=known_unit_price)
            if check is None or self.stopped:
                return
            c_bal, c_cost, c_qty = check["balance"], check["total_cost"], check["qty"]
            over_budget = (
                (c_bal is not None and c_cost is not None and c_cost > c_bal)
                or self._shop_confirm_disabled(check["frame"])
            )
            if over_budget or (c_qty is not None and c_qty > desired):
                if c_qty is not None and c_qty <= 1:
                    return
                if not self.action("Click", target=SHOP_MODAL_MINUS_BOX):
                    return
                self.pause(0.2)
            elif c_qty is not None and c_qty < desired and not over_budget:
                if not self.action("Click", target=SHOP_MODAL_PLUS_BOX):
                    return
                self.pause(0.2)
            else:
                return

    def _exchange_shop_item(self, target):
        self.require(self.ui.find(roi=self.ui.roi("AreaMiraCrownShopItemList"),
                                  pattern=rf"^{re.escape(target)}(?:\s*[xX×]\s*\d+)?$",
                                  scroll=False), f"未找到“{target}”的兑换按钮")
        if not self.wait_asset("ButtonMiraCrownShopMax"):
            self._close_shop_modal()
            self.log(f"“{target}”当前无法继续兑换，跳过。")
            return
        info = self._read_shop_modal()
        if info is None:
            self._close_shop_modal()
            return
        balance = info["balance"]
        unit_price = info["unit_price"]
        remaining = info["remaining"]
        if remaining is not None and remaining <= 0:
            self._close_shop_modal()
            self.log(f"“{target}”本期已兑完，跳过。")
            return
        max_affordable = None
        if balance is not None and unit_price is not None and unit_price > 0:
            max_affordable = balance // unit_price
            if max_affordable <= 0:
                self._close_shop_modal()
                self.log(f"“{target}”所需晶石不足（当前 {balance}，单价 {unit_price}），跳过。")
                return
        desired = (
            min(remaining, max_affordable)
            if (remaining is not None and max_affordable is not None)
            else remaining
        )
        if desired is None or (remaining is not None and desired >= remaining):
            # Either affordable covers the full limit, or limit/price OCR missed:
            # jump to Max (retrying if the modal's open transition swallowed the click),
            # then inspect actual max qty and adjust down if over budget.
            expected_max = desired if desired is not None else remaining
            after_max = None
            for _ in range(3):
                self.require(self.wait_asset("ButtonMiraCrownShopMax", click=True), "未找到最大数量按钮")
                self.pause(0.3)
                after_max = self._read_shop_modal(known_unit_price=unit_price)
                if after_max is None or self.stopped:
                    break
                if expected_max is None or expected_max <= 1:
                    break
                if after_max["qty"] is not None and after_max["qty"] >= expected_max:
                    break
                if self._shop_confirm_disabled(after_max["frame"]):
                    break
            if after_max is not None:
                a_bal = after_max["balance"] if after_max["balance"] is not None else balance
                a_unit = after_max["unit_price"] or unit_price
                if a_unit is not None:
                    unit_price = a_unit
                a_cost = after_max["total_cost"]
                a_qty = after_max["qty"]
                max_over_budget = (
                    (a_bal is not None and a_cost is not None and a_cost > a_bal)
                    or self._shop_confirm_disabled(after_max["frame"])
                )
                if max_over_budget:
                    if a_bal is not None and a_unit is not None and a_unit > 0:
                        affordable = a_bal // a_unit
                        if affordable <= 0:
                            self._close_shop_modal()
                            self.log(f"“{target}”所需晶石不足（当前 {a_bal}，单价 {a_unit}），跳过。")
                            return
                        max_qty = a_qty if a_qty is not None else remaining
                        desired = min(max_qty, affordable) if max_qty is not None else affordable
                        self._adjust_shop_qty(
                            desired,
                            remaining=max_qty,
                            current_qty=max_qty,
                            at_max=True,
                            known_unit_price=a_unit,
                        )
                    else:
                        step_budget = min(30, max(1, (a_qty or remaining or 10) - 1))
                        for _ in range(step_budget):
                            if self.stopped or not self.action("Click", target=SHOP_MODAL_MINUS_BOX):
                                break
                            self.pause(0.2)
                            probe = self._read_shop_modal(known_unit_price=a_unit)
                            if probe is None or not self._shop_confirm_disabled(probe["frame"]):
                                break
                elif desired is not None and a_qty is not None and a_qty < desired:
                    self._adjust_shop_qty(
                        desired,
                        remaining=remaining,
                        current_qty=a_qty,
                        known_unit_price=a_unit,
                    )
        elif desired >= 1:
            self._adjust_shop_qty(
                desired,
                remaining=remaining,
                current_qty=info["qty"] or 1,
                known_unit_price=unit_price,
            )

        final = self._read_shop_modal(known_unit_price=unit_price)
        if final is None or self.stopped:
            self._close_shop_modal()
            return
        if (
            (final["balance"] is not None
             and final["total_cost"] is not None
             and final["total_cost"] > final["balance"])
            or self._shop_confirm_disabled(final["frame"])
        ):
            self._close_shop_modal()
            if final["balance"] is not None and final["total_cost"] is not None:
                self.log(
                    f"“{target}”晶石不足（当前 {final['balance']}，合计需 {final['total_cost']}），跳过。"
                )
            else:
                self.log(f"“{target}”所需晶石不足，跳过。")
            return
        if desired is not None and final["qty"] is not None and final["qty"] > desired:
            self._close_shop_modal()
            self.log(f"“{target}”兑换数量核对异常（期望 {desired}，实际 {final['qty']}），跳过。")
            return
        self.require(self.wait_asset("ButtonMiraCrownShopConfirm", click=True), "未找到兑换确认按钮")
        if self.reward_popup():
            qty_note = f"×{final['qty']}" if final["qty"] else ""
            self.log(f"已兑换“{target}”{qty_note}。")
        else:
            self.log(f"“{target}”未确认兑换结果，已关闭弹窗并跳过。", detail=True)
        self._close_shop_modal()
        self.pause(.5)

    def rewards(self, account):
        self.require(self.open_summit(), "未能进入巅峰赛")
        award = self.ui.feature(text="赛事嘉奖|献予胜者的嘉奖", roi=[0, 0, 1280, 230])
        self.require(self.ui.enter_page(lambda: self.wait_asset("ButtonMiraCrownAward", click=True),
            award, source="MaaNikki_Crown_SummitReady", recover=self.open_summit), "未能进入赛事嘉奖")
        self.claim_awards(account, award)
        if self.stopped:
            return
        self.require(self.ui.enter_page(lambda: self.key("menu", 0), "MaaNikki_Crown_SummitReady",
            source=award, recover=self.open_summit), "未能关闭赛事嘉奖")
        if not parameters(self.context, "MaaNikki_Crown_Rewards").get("value", False):
            return
        raw = parameters(self.context, "MaaNikki_Crown_Targets").get("value")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            raw = "启示水晶,共鸣水晶"
        targets = [part.strip() for part in str(raw).replace("，", ",").split(",") if part.strip()]
        if not targets:
            return
        shop = self.ui.feature(text="晶石兑换", roi=[0, 0, 1280, 230])
        self.require(self.ui.enter_page(lambda: self.wait_asset("ButtonMiraCrownShop", click=True),
            shop, source="MaaNikki_Crown_SummitReady", recover=self.open_summit), "未能进入晶石兑换")
        for target in dict.fromkeys(targets):
            if self.stopped:
                return
            self._exchange_shop_item(target)

    def target_stars(self):
        raw = parameters(self.context, "MaaNikki_Crown_TargetStars").get("value")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            raw = 12
        if isinstance(raw, bool) or re.fullmatch(r"(?:[1-9]|1[0-9]|2[0-4])", str(raw).strip()) is None:
            raise ValueError("巅峰赛完成目标须为1至24星")
        return int(str(raw).strip())

    def read_progress(self, account, *, source="calendar"):
        if source == "calendar":
            self.require(self.ui.calendar(), "未能打开奇想日历")
            base_roi = list(self.ui.roi("AreaMiraCrownOverview"))
            roi = [
                base_roi[0],
                base_roi[1],
                max(base_roi[2], CALENDAR_PROGRESS_ROI[2]),
                max(base_roi[3], CALENDAR_PROGRESS_ROI[3]),
            ]
        elif source == "awards":
            roi = [820, 175, 110, 45]
        else:
            raise ValueError("未知的巅峰赛星数来源")
        previous, progress = None, None
        for _ in range(6):
            frame = self.capture()
            raw = self.text(roi, image=frame) if frame is not None else ""
            value = parse_progress(raw)
            if value is None and source == "calendar":
                if re.search(r"尚未解锁|未解锁", raw):
                    value = "locked"
                elif frame is not None:
                    # Whole-card locked state centers "尚未解锁" with no 搭配赛/巅峰赛 rows.
                    # Exclude unlocked cards where only row 3 (争锋赛) says "尚未解锁".
                    card_raw = self.text([720, 290, 320, 100], image=frame)
                    if (
                        re.search(r"尚未解锁|未解锁", card_raw)
                        and not re.search(r"巅峰赛|搭配赛", card_raw)
                    ):
                        value = "locked"
            if value is not None and value == previous:
                progress = value
                break
            previous = value
            if not self.pause(.4):
                break
        if progress == "locked":
            return None
        self.require(progress is not None, "未能读取巅峰赛进度")
        # Persist only an observed star count, including zero. Successful
        # inputs or a completed challenge flow do not establish its star score.
        account.record_crown_progress(*progress, period=period_key("crown"), source=source)
        return progress

    def _settle_if_report(self):
        """Settle a 巅峰赛速报 modal that Esc cannot close, keeping report_reward_claimed accurate."""
        with self.observe():
            is_report = self.hit("MaaNikki_Crown_ReportReady")
            is_entry_reward = (
                not is_report
                and self.hit("MaaNikki_Crown_EntryRewardReady")
                and self.hit("MaaNikki_Crown_SummitFeature")
            )
        if is_report or is_entry_reward:
            return self.settle_summit_entry()
        return False

    def run_crown(self, account, target):
        self.log("正在检查巅峰赛进度；切出游戏会暂停，切回后自动继续。")
        # If the game is already showing the 巅峰赛速报 modal before we start,
        # Esc cannot close it during calendar/map navigation; claim it first.
        # Reset report_reward_claimed afterward because read_progress() reads the
        # updated stars and challenge() will later re-enter Summit fresh.
        if self._settle_if_report():
            self.report_reward_claimed = False
        # The calendar exposes the same star count inside and outside home.
        # World preparation is needed only when entering the challenge/lobby.
        progress = self.read_progress(account)
        if progress is None:
            self.log("奇迹之冠巅峰赛尚未解锁，本次跳过。")
            return True
        current, total = progress
        self.log(f"奇迹之冠巅峰赛进度：{current}/{total} 星，完成目标 {target} 星。")
        if account.complete("crown", target_stars=target):
            self.log("本期巅峰赛已达标并领完嘉奖，跳过。")
            return True
        challenge_needed = current < target
        if not challenge_needed:
            self.log("本期巅峰赛星数已达标，直接领取嘉奖。")
        from .starsea import HUB, Starsea
        travel = Starsea(self, self.ui.resource)
        try:
            with self.input_guard():
                teleporter = travel.teleporter()
                if teleporter.player_in_home():
                    self.log("当前位于家园，正在传送到星海无界枢纽后处理巅峰赛。", detail=True)
                    teleporter.transport(HUB)
                elif not self.main():
                    # Closing the map can uncover a 巅峰赛速报 modal underneath that
                    # Esc cannot dismiss; settle it onto SummitReady directly.
                    self.require(
                        self._settle_if_report(),
                        "确认当前地图后未能返回主界面",
                    )
        finally:
            travel.report("crown_world")
        with self.input_guard():
            if challenge_needed:
                state = self.challenge(current_stars=current)
                if state not in {"rewards", "finished"}:
                    return False
            if self.stopped:
                return False
            self.rewards(account)
            if self.stopped:
                return False
            self.require(self.main(), "挑战后未能返回主界面")
            final, total = self.read_progress(account)
            self.log(f"巅峰赛本期星数：{current} → {final}/{total} 星，完成目标 {target} 星。")
            try_record_adventure_entry(
                ROOT,
                self,
                category="crown",
                task="crown",
                title="奇迹之冠巅峰赛",
                detail=f"本期进度 {final}/{total} 星（本次推进 {current} → {final}）",
                runs=1,
                meta={"stars": final, "total": total},
                upsert_key="crown_daily",
            )
            return not self.stopped
