"""Maa action for the realm challenge priority queue (无畏心芒试炼 / 每周幻境 / 焕新材料 / 制衣材料 / 五星闪光 → 默认副本)."""
from __future__ import annotations

import traceback
import cv2
from maa.custom_action import CustomAction

from registration import agent_action
from task_control import TaskStopped
from daily import run_state
from daily.gameplay import Gameplay
from daily.runtime import Executors, parameters
from collection.double_rewards import DoubleRunSummary, run_double_priority
from collection.material_pursuit import run_material_goals
from collection.realm_goals import GOAL_LABELS, parse_realm_queue
from .blessing_pursuit import glow_shortfall

FALLBACK_KINDS = {"MaaNikki_Jihua": "jihua", "MaaNikki_Bless": "bless", "MaaNikki_Monster": "monster"}
STANDALONE_GOALS = ("fearless", "weekly")
HANDOFF_NODES = {
    "glow": "MaaNikki_BlessingPursuit",
    "fallback": "MaaNikki_RealmEnergy",
    "done": "MaaNikki_RealmReview",
    "failed": "MaaNikki_RealmReviewFailed",
    "weekly": "MaaNikki_RealmWeekly",
    "fearless": "MaaNikki_RealmFearless",
}


def fallback_kind(context) -> str | None:
    energy = context.get_node_data("MaaNikki_RealmEnergy") or {}
    for item in energy.get("next", []):
        name = item if isinstance(item, str) else item.get("name") if isinstance(item, dict) else None
        if name in FALLBACK_KINDS:
            return FALLBACK_KINDS[name]
    return None


@agent_action("nikki.realm_queue")
class RealmQueueAction(CustomAction):
    """Before every batch, farm the first enabled goal that is still short; then fall through."""

    def run(self, context, argv):
        rt = Executors(context)
        node = argv.node_name
        failed = False
        last_kind = None
        collection_used = False
        param = parameters(context, node)
        double_summary = DoubleRunSummary()
        try:
            order = param.get("order")
            goals = parse_realm_queue(order)
            organize = parameters(context, "MaaNikki_Pursuit_OrganizeOption").get("mode", "auto")
            resumed = param.get("after_goal")
            double_done = bool(param.get("double_done"))
            blessing_overflow = bool(param.get("blessing_overflow"))
            if not resumed and not double_done:
                double_summary = run_double_priority(rt)
                blessing_overflow |= double_summary.blessing_overflow
                if double_summary.spent:
                    last_kind = double_summary.last_kind
                    collection_used = double_summary.collection_used
            if resumed in goals:
                goals = goals[goals.index(resumed) + 1:]
            standalone_next = None
            for index, goal in enumerate(goals):
                if goal in STANDALONE_GOALS:
                    # Goals ranked above a finite standalone trial get the energy first.
                    goals, standalone_next = goals[:index], goal
                    break
            if not resumed:
                labels = [GOAL_LABELS[goal] for goal in parse_realm_queue(order)]
                rt.log("幻境挑战顺序：" + " → ".join(labels + ["默认副本"]) + "。")
            if goals:
                handoff, mat_kind = run_material_goals(rt, goals, lambda role: glow_shortfall(rt, role, organize))
                if mat_kind is not None:
                    last_kind = mat_kind
            else:
                handoff = "fallback"
            if standalone_next:
                if handoff == "fallback":
                    handoff = standalone_next
                elif handoff == "glow":
                    rt.log(
                        f"幻境挑战顺序：五星闪光排在{GOAL_LABELS[standalone_next]}前，"
                        f"收齐所选范围后才会继续{GOAL_LABELS[standalone_next]}。"
                    )
            if (
                handoff == "fallback"
                and double_summary.spent
                and double_summary.remaining_energy is not None
            ):
                fb = fallback_kind(context)
                if fb and double_summary.remaining_energy < Gameplay.MIN_ENERGY[fb]:
                    handoff = "done"
            if handoff == "fallback" and blessing_overflow and fallback_kind(context) == "bless":
                rt.log("祝福闪光数量已超过容量上限，跳过默认祝福闪光副本，不再重复尝试；请先清理或分解祝福闪光。")
                handoff = "failed"
        except TaskStopped:
            raise
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, cv2.error) as error:
            if not rt.stopped:
                rt.diagnostic("realm_queue", str(error), details={"traceback": traceback.format_exc()[-3000:]})
            rt.log(f"幻境挑战顺序中断：{error}。剩余活跃能量改用默认副本。")
            handoff, failed = "fallback", True
        if rt.stopped:
            return False
        if handoff in STANDALONE_GOALS:
            # The standalone goal node returns here; the resumed queue continues after it.
            return context.override_pipeline({node: {
                "next": [HANDOFF_NODES[handoff]],
                "custom_action_param": {
                    **param,
                    "after_goal": handoff,
                    "double_done": True,
                    "blessing_overflow": blessing_overflow,
                }}})
        kind = "bless" if handoff == "glow" else fallback_kind(context) if handoff == "fallback" else last_kind
        run_state.update_realm(rt, kind=kind, collection=(handoff == "glow" or collection_used))
        overrides = {node: {
            "next": [HANDOFF_NODES[handoff]],
            "custom_action_param": {**param, "double_done": True},
        }}
        if handoff == "fallback":
            overrides["MaaNikki_RealmEnergy"] = {"focus": {"Node.Action.Starting": (
                "刷取顺序中断，正在用剩余活跃能量挑战默认副本。"
                if failed else "刷取顺序中的目标已完成，正在用剩余活跃能量挑战默认副本。")}}
        if failed:
            # The fallback still spends the energy, but settlement reports the failure.
            for name, fallback in FALLBACK_KINDS.items():
                overrides[name] = {"next": ["MaaNikki_RealmReviewFailed"], "on_error": ["MaaNikki_RealmReviewFailed"],
                                   "custom_action_param": {"kind": fallback, "return_page": "calendar"}}
        return context.override_pipeline(overrides)
