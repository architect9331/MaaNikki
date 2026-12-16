"""Maa action for 无畏心芒试炼 (3.0 daily Monster realm trial, 3 runs/day × 20 energy)."""
from __future__ import annotations

from datetime import datetime, timezone
import cv2
from maa.custom_action import CustomAction

from account_state import AccountState, game_day
from adventure_report import try_record_adventure_entry
from daily import run_state
from daily.gameplay import Gameplay
from daily.runtime import Executors
from daily.settings import ROOT
from registration import agent_action
from task_control import TaskStopped, active_session

FEARLESS_ENERGY_PER_RUN = 20
FEARLESS_DEFAULT_TOTAL = 3


def _known_uid(rt) -> str | None:
    session = active_session()
    return getattr(rt, "_account_uid", None) or (getattr(session, "account_uid", None) if session else None)


def _today_skip_reason(rt) -> str | None:
    """Return 'capped' or 'completed' when today's observation already proved no runs are needed."""
    uid = _known_uid(rt)
    if not uid:
        return None
    try:
        account = AccountState(ROOT, uid, rt)
        obs = (account.load().get("observations") or {}).get("fearless_trial")
        if not isinstance(obs, dict) or obs.get("game_day") != game_day().isoformat():
            return None
        if obs.get("status") == "capped":
            return "capped"
        if obs.get("remaining") == 0:
            return "completed"
        return None
    except Exception:
        return None


def _record_fearless_state(
    rt,
    *,
    status: str,
    remaining: int | None,
    total: int = FEARLESS_DEFAULT_TOTAL,
) -> None:
    """Best-effort daily progress observation using an already-known account UID."""
    uid = _known_uid(rt)
    if not uid:
        return
    try:
        account = AccountState(ROOT, uid, rt)
        today = game_day().isoformat()
        now = datetime.now(timezone.utc).isoformat()
        safe_total = max(1, int(total or FEARLESS_DEFAULT_TOTAL))
        safe_rem = max(0, min(safe_total, int(remaining))) if remaining is not None else None

        def update(data):
            obs = data.setdefault("observations", {})
            obs["fearless_trial"] = {
                "game_day": today,
                "status": status,
                "remaining": safe_rem,
                "total": safe_total,
                "observed_at": now,
            }

        account.update(update)
    except Exception:
        pass


def _read_fearless_state(game: Gameplay):
    remaining = total = energy = None
    for _ in range(3):
        rem, tot, en = game.fearless_state()
        if rem is not None:
            remaining, total = rem, tot
        if en is not None:
            energy = en
        if remaining is not None:
            return remaining, total or FEARLESS_DEFAULT_TOTAL, energy
        if not game.rt.pause(0.3):
            break
    return remaining, total or FEARLESS_DEFAULT_TOTAL, energy


@agent_action("nikki.fearless_challenge")
class FearlessChallengeAction(CustomAction):
    """Run daily 无畏心芒试炼 inside 魔物试炼幻境, skipping gracefully if not unlocked."""

    def run(self, context, argv):
        rt = Executors(context)
        combined = argv.node_name == "MaaNikki_RealmFearless"
        recovered = False
        entered_monster = False

        def steps():
            nonlocal recovered, entered_monster
            if combined and not context.override_pipeline({argv.node_name: {"on_error": []}}):
                rt.log("无畏心芒试炼设置未能应用，本次停止。")
                return False

            skip_reason = _today_skip_reason(rt)
            if skip_reason == "capped":
                rt.log("「无畏心芒试炼」无畏辉晶已达获取上限，自动跳过。")
                return True
            if skip_reason == "completed":
                rt.log("今日无畏心芒试炼奖励次数已用完（3/3），自动跳过。")
                return True

            if not rt.ui.calendar():
                return False

            game = Gameplay(rt)
            energy = game.read_energy()
            if energy is not None and energy < FEARLESS_ENERGY_PER_RUN:
                return game.exhausted(True, energy)

            if not rt.ui.realm("monster"):
                return False
            entered_monster = True

            select_status = game.select_fearless_level()
            if select_status == "not_unlocked":
                _record_fearless_state(rt, status="not_unlocked", remaining=None)
                rt.log("魔物试炼列表中未找到「无畏心芒试炼」（可能尚未解锁 3.0 进度），本次自动跳过。")
                return True
            if select_status != "selected":
                rt.diagnostic("fearless_select", "未能定位或选中无畏心芒试炼")
                rt.log("未能选中无畏心芒试炼，本次跳过并继续后续目标。")
                return False

            remaining, total, stage_energy = _read_fearless_state(game)
            if stage_energy is not None:
                energy = stage_energy

            if game.fearless_reward_capped():
                _record_fearless_state(rt, status="capped", remaining=remaining, total=total)
                rt.log("「无畏心芒试炼」无畏辉晶已达获取上限，自动跳过。")
                return True

            if remaining == 0:
                _record_fearless_state(rt, status="completed", remaining=0, total=total)
                rt.log(f"今日无畏心芒试炼奖励次数已用完（0/{total}），自动跳过。")
                return True

            if game.fearless_quick_challenge_locked():
                _record_fearless_state(rt, status="quick_locked", remaining=remaining, total=total)
                rt.log("「无畏心芒试炼」尚未首次通关，无法使用快速挑战，本次自动跳过。")
                return True

            if remaining is None:
                if not rt.hit("MaaNikki_Monster_Quick"):
                    _record_fearless_state(rt, status="quick_locked", remaining=None, total=total)
                    rt.log("「无畏心芒试炼」快速挑战暂不可用（可能尚未首次通关），本次自动跳过。")
                    return True
                rt.diagnostic("fearless_quota", "无法读取无畏心芒试炼今日剩余次数")
                rt.log("无法读取无畏心芒试炼今日剩余次数，本次停止该项。")
                return False

            if energy is not None and energy < FEARLESS_ENERGY_PER_RUN:
                _record_fearless_state(rt, status="available", remaining=remaining, total=total)
                return game.exhausted(True, energy)

            affordable = (energy // FEARLESS_ENERGY_PER_RUN) if energy is not None else remaining
            planned_runs = max(1, min(remaining, affordable))
            rt.log(f"正在完成无畏心芒试炼（今日剩余 {remaining}/{total} 次，计划挑战 {planned_runs} 次）。")

            if not rt.ui.enter_page(
                lambda: rt.click_template("MaaNikki_Monster_Quick", attempts=1, wait_seconds=0),
                "MaaNikki_Monster_Confirm",
                source="MaaNikki_Monster_Quick",
                attempts=2,
            ):
                if (
                    not rt.stopped
                    and rt.hit("MaaNikki_Monster_PageReady")
                    and not rt.hit("MaaNikki_Monster_Confirm")
                    and not rt.hit("MaaNikki_Monster_Cancel")
                ):
                    _record_fearless_state(rt, status="quick_locked", remaining=remaining, total=total)
                    rt.log("「无畏心芒试炼」快速挑战暂不可用（请先手动首次通关一次），本次自动跳过。")
                    return True
                return game.confirm_unavailable(
                    "fearless",
                    True,
                    "MaaNikki_Monster_Cancel" if rt.hit("MaaNikki_Monster_Cancel") else None,
                )

            if planned_runs > 1:
                if not rt.click_template("MaaNikki_Monster_Max", wait_seconds=0.25):
                    rt.ui.dismiss_realm_confirm("MaaNikki_Monster_Cancel")
                    return False

            if not rt.click_template("MaaNikki_Monster_Confirm"):
                return game.confirm_unavailable("fearless", True, "MaaNikki_Monster_Cancel")

            result = rt.ui.skip_reward()
            if (
                not result
                and not rt.stopped
                and rt.hit("MaaNikki_Monster_Confirm")
                and not rt.text([380, 200, 520, 340], r"(?:活跃)?能量(?:不足|不够)|体力(?:不足|不够)")
            ):
                if rt.click_template("MaaNikki_Monster_Confirm"):
                    result = rt.ui.skip_reward()

            if not result and not rt.stopped and (
                rt.hit("MaaNikki_Monster_Cancel") or rt.hit("MaaNikki_Monster_Confirm")
            ):
                return game.confirm_unavailable(
                    "fearless",
                    True,
                    "MaaNikki_Monster_Cancel" if rt.hit("MaaNikki_Monster_Cancel") else None,
                )

            if not result:
                if not rt.stopped:
                    rt.diagnostic("fearless_reward", "无畏心芒试炼挑战奖励领取结果待确认")
                    rt.log("无畏心芒试炼奖励领取结果待确认，请检查游戏画面。")
                return False

            rt.pause(0.3)
            rem_after, total_after, _ = _read_fearless_state(game)
            capped_after = game.fearless_reward_capped()
            final_total = total_after or total
            if rem_after is not None and rem_after < remaining:
                completed_runs = remaining - rem_after
                final_remaining = rem_after
            else:
                completed_runs = planned_runs
                final_remaining = max(0, remaining - completed_runs)

            _record_fearless_state(
                rt,
                status="capped" if capped_after else ("completed" if final_remaining == 0 else "available"),
                remaining=final_remaining,
                total=final_total,
            )
            energy_spent = completed_runs * FEARLESS_ENERGY_PER_RUN
            run_state.update_realm(rt, kind="monster", collection=False)
            try_record_adventure_entry(
                ROOT,
                rt,
                category="realm",
                task="fearless",
                title="魔物试炼 · 无畏心芒试炼",
                detail=f"消耗 {energy_spent} 活跃能量 · {completed_runs} 次",
                energy_spent=energy_spent,
                runs=completed_runs,
                items={},
            )
            if capped_after:
                rt.log(f"无畏心芒试炼已完成 {completed_runs} 次，无畏辉晶已达获取上限。")
            else:
                rt.log(f"无畏心芒试炼已完成 {completed_runs} 次（今日剩余 {final_remaining}/{final_total}）。")
            return True

        returned = True
        try:
            ok = steps()
        except TaskStopped:
            raise
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, cv2.error) as error:
            if not rt.stopped:
                rt.diagnostic("fearless_challenge", str(error))
            rt.log(f"无畏心芒试炼停止：{error}")
            ok = False
        finally:
            if not rt.stopped and entered_monster:
                rt.ui.dismiss_realm_confirm("MaaNikki_Monster_Cancel")
            if not ok and combined and not rt.stopped:
                recovered = rt.main()
                if recovered and not context.override_pipeline({
                    argv.node_name: {"on_error": ["MaaNikki_RealmFearlessIncomplete"]},
                    "MaaNikki_RealmReview": {"custom_action_param": {
                        "stage": "settle", "realm_success": False,
                    }},
                }):
                    rt.log("未能恢复后续幻境流程，本次停止。")
            if not rt.stopped and not recovered and entered_monster:
                returned = rt.ui.calendar() if combined else rt.main()
                if not returned:
                    rt.log("无畏心芒试炼未能返回后续步骤需要的页面，本项停止。")
        return bool(ok and returned)
