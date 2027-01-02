"""Priority scheduler for timed and welcome-back double-reward realm bonuses."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import math
import re

import cv2
import numpy as np

from account_state import AccountState, period_key
from adventure_report import try_record_adventure_entry
from action.blessing_pursuit import (
    ORGANIZE_OPTIONS,
    blessing_focus,
    blessing_mode,
    blessing_rainbow_reserve,
    blessing_region_order,
    glow_shortfall,
    organization_issue,
)
from action.weekly_challenge import TARGETS as WEEKLY_TARGETS, _record_weekly_state, read_count as read_weekly_count
from client_config import logs_dir
from collection.backpack import ensure_backpack_scanned, renewal_source, wardrobe_snapshot
from collection.inventory_workflow import FiveStarInventory
from collection.material_pursuit import (
    effective_realm_runs,
    execute_material_run,
    goal_has_jihua_potential,
    goal_has_monster_potential,
    goal_missing_baseline,
    jihua_goal_deficits,
    load_catalogs,
    needed_material_map,
    realm_goal_deficits,
    record_accrual,
    record_material_history,
)
from collection.organize import organize_inventory
from collection.pursuit import FiveStarPursuit
from collection.realm_goals import GOAL_LABELS, parse_realm_queue
from collection.scanner import RescanSlot
from collection.statistics import is_enabled as stats_enabled, upload
from core.hooks import register_service
from daily import run_state
from daily.gameplay import Gameplay
from daily.runtime import Executors, parameters
from daily.runtime_energy import (
    DOUBLE_EXEC_ORDER,
    JIHUA_LEVEL_IDS,
    OVERVIEW_BADGE_ROIS,
    STAGE_BUTTON_DOUBLE_ROI,
    STAGE_ENERGY_ROI,
    STAGE_QUOTA_ROI,
    _PRIMARY_PATTERNS,
    _WB_PATTERNS,
    _badge_present,
    _crop_upscaled,
    _ocr_upscaled_line,
    _parse_stage_double_text,
    _read_stage_double_quota,
    _read_stage_energy,
    load_realm_policy,
    material_mode_uses_default,
    overview_double_badges,
    read_stage_double_quota,
)
from daily.settings import ROOT
from daily.ui import expected_text, fields
from data_paths import data_path
from task_control import TaskStopped


@dataclass
class DoubleRunSummary:
    spent: bool = False
    last_kind: str | None = None
    collection_used: bool = False
    remaining_energy: int | None = None
    blessing_overflow: bool = False


def _load_double_config(rt) -> dict:
    return load_realm_policy(rt)


def _has_material_candidate(kind: str, config: dict, role: dict, crafting: dict, scoring: dict) -> bool:
    use_default, _ = material_mode_uses_default(config, kind)
    if use_default:
        return True
    checker = goal_has_jihua_potential if kind == "jihua" else goal_has_monster_potential
    return any(
        (not wardrobe_snapshot(role) and (goal == "crafting" or renewal_source(role.get("materials") or {}) == "plan"))
        or checker(goal, role, crafting, scoring)
        for goal in (config.get("queue_goals") or ())
        if goal in ("renewal", "crafting")
    )


def _read_account_readonly(account: AccountState) -> dict:
    return account._load_readonly() if hasattr(account, "_load_readonly") else account.load()


def run_shared_bless_collection(
    rt,
    account: AccountState,
    policy: dict,
    *,
    max_runs: int | None,
    full_workflow: bool,
    organize_if_missing: bool,
    organized_once: bool = False,
    farm_only_override: bool | None = None,
    skip_prefix_scan: bool = False,
    allow_always_organize: bool = True,
    run_mode: str | None = None,
) -> dict:
    """Execute 5-star missing-color blessing realm runs cleanly for double or Zhaoxi supplement."""
    catalog = json.loads(data_path("resource/data/blessing_catalog.json").read_text(encoding="utf-8"))
    workflow = policy.get("workflow", "managed")
    farm_only = workflow == "farm_only" if farm_only_override is None else bool(farm_only_override)
    organize = policy.get("organize", "auto")
    if organize not in ORGANIZE_OPTIONS:
        raise ValueError("未知祝福闪光整理选项")

    issue = organization_issue(rt, catalog)
    need_organize = (
        ((not organized_once and allow_always_organize and organize != "auto") or issue is not None)
        if full_workflow
        else (issue is not None)
    )
    if need_organize:
        if not organize_if_missing:
            return {"status": "fallback", "reason": "no_organization", "organized_once": organized_once}
        rt.log(
            "限时双倍插队 · 灵感迸发：正在核对并整理全部祝福闪光。"
            if full_workflow
            else "朝夕心愿补分 · 祝福闪光：正在建立祝福闪光仓库整理记录。",
            ui_text="双倍插队：整理祝福闪光仓库。" if full_workflow else "朝夕补分：整理祝福闪光仓库。",
        )
        org_result = organize_inventory(
            rt,
            catalog,
            allow_unlock=False if farm_only else bool(ORGANIZE_OPTIONS[organize]),
            read_only=farm_only,
        )
        organized_once = True
        if not org_result["published"] and organization_issue(rt, catalog) is not None:
            return {
                "status": "organize_failed" if full_workflow else "fallback",
                "reason": "organize_incomplete",
                "organized_once": organized_once,
            }

    effective_mode = run_mode or ("double_bless" if farm_only else "zhaoxi_bless")
    folder_root = "blessing-pursuit" if (full_workflow or effective_mode == "double_bless") else "daily-bless"
    folder = logs_dir(ROOT) / folder_root / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    folder.mkdir(parents=True, exist_ok=True)
    pursuit = FiveStarInventory(rt, catalog, folder)
    pursuit.reserve_bling = int(policy.get("reserve_bling", 0) or 0)
    pursuit.share_statistics = bool(policy.get("share_stats", False))
    role_state = _read_account_readonly(account)
    try:
        flow = FiveStarPursuit(
            pursuit,
            decompose_duplicates=bool(policy.get("decompose", False)),
            auto_bling=False,
            chance_priority=True,
            share_statistics=pursuit.share_statistics,
            farm_only=farm_only,
            skip_prefix_scan=skip_prefix_scan,
            reserve_bling=pursuit.reserve_bling,
            focus_sets=blessing_focus(role_state, catalog),
            power_mode=(blessing_mode(role_state) == "power"),
            max_farm_runs=max_runs,
            region_order=blessing_region_order(role_state),
            rainbow_reserve=blessing_rainbow_reserve(role_state),
        )
        if full_workflow:
            if flow.target_complete():
                return {"status": "complete", "organized_once": organized_once}
            rt.log(f"限时双倍插队 · 灵感迸发（智能选择）：按当前缺色顺位挑战（本次双倍上限 {max_runs} 次）。")
            flow.run()
            spent = any(
                op.get("kind") == "realm" and op.get("input_attempted") is not False
                for op in pursuit.report["operations"]
            )
            return {
                "status": "done",
                "spent": spent,
                "complete": flow.target_complete(),
                "organized_once": organized_once,
            }

        if farm_only:
            if effective_mode == "double_bless":
                rt.log(f"限时双倍插队 · 灵感迸发（仅刷胚子）：按已有记录的缺色顺位挑战（上限 {max_runs} 次，升级与锁定留待全收集统一处理）。")
            flow._run_farm_only(mode=effective_mode)
            if pursuit.report.get("phase") == "recovery_pending":
                return {"status": "fallback", "spent": False, "reason": "recovery_pending", "organized_once": organized_once}
            if pursuit.report.get("warehouse_full"):
                return {"status": "warehouse_full", "organized_once": organized_once}
            supply = pursuit.report.get("supply_result") or {}
            status = supply.get("status")
            if status == "reward_confirmed":
                return {
                    "status": "spent",
                    "spent": True,
                    "complete": flow.target_complete(),
                    "source": supply.get("source"),
                    "organized_once": organized_once,
                }
            if status == "energy_exhausted":
                return {"status": "energy_exhausted", "spent": False, "organized_once": organized_once}
            if flow.target_complete():
                return {"status": "complete", "organized_once": organized_once}
            return {
                "status": "fallback",
                "spent": False,
                "reason": str(status or "unavailable"),
                "organized_once": organized_once,
            }

        pursuit.prepare(effective_mode)
        if flow.target_complete():
            pursuit.finish("当前收集范围的五星颜色已收齐，改用默认关卡")
            return {"status": "complete", "organized_once": organized_once}
        if not flow.make_room():
            pursuit.finish("祝福闪光仓库已满，本次未刷取")
            return {"status": "warehouse_full", "organized_once": organized_once}

        acquired = bool(flow.spend_energy())
        supply = pursuit.report.get("supply_result") or {}
        status = supply.get("status")
        if status == "reward_confirmed" and acquired:
            pursuit.finish("朝夕补分已完成 1 次缺色祝福闪光挑战，新增胚子待后续整理升级")
            return {"status": "spent", "source": supply.get("source"), "organized_once": organized_once}
        if status == "energy_exhausted":
            pursuit.finish("活跃能量不足，本次未提交祝福闪光挑战")
            return {"status": "energy_exhausted", "organized_once": organized_once}
        pursuit.finish("当前缺色祝福闪光副本暂不可用")
        return {"status": "fallback", "reason": str(status or "unavailable"), "organized_once": organized_once}
    except RescanSlot as error:
        pursuit.record_interruption(error, reason="焦点变化使列表状态失效")
        raise RuntimeError("焦点变化使当前祝福闪光升级或列表状态失效") from error
    except Exception as error:
        pursuit.record_interruption(error, reason=str(error))
        raise
    finally:
        try:
            if full_workflow:
                pursuit.log_progress("双倍插队结束" if pursuit.report.get("complete") else "双倍插队阶段完成")
            pursuit.record_history()
            if pursuit.share_statistics:
                upload(pursuit.store.account, ROOT, catalog_version=pursuit.catalog["version"])
            if pursuit.prepared and "inventory" not in pursuit.report:
                pursuit.checkpoint()
            else:
                pursuit.save()
        except (OSError, ValueError, KeyError, TypeError):
            pass

def _run_double_weekly(
    rt,
    config: dict,
    energy: int | None,
    weekly_cal_count: tuple[int, int] | None,
) -> tuple[bool, int | None, bool]:
    priority = config["weekly_priority"]
    targets = [
        (node, label)
        for node, label in WEEKLY_TARGETS
        if (rt.context.get_node_data(node) or {}).get("enabled", False)
    ]
    if not targets:
        rt.log("深度突破双倍：未勾选每周幻境目标，跳过。")
        return False, energy, False
    targets.sort(key=lambda item: 0 if item[0].rsplit("_", 1)[-1] == priority else 1)

    if not rt.ui.realm("weekly"):
        rt.log("深度突破双倍：未能进入心之突破幻境页面，跳过。")
        return False, energy, False
    quota, _, stage_energy = _read_stage_double_quota(rt, "weekly", expect_double=True)
    if stage_energy is not None:
        energy = stage_energy
    if not quota or quota <= 0:
        rt.log("深度突破双倍：本周双倍次数已用完或未确认双倍标识，跳过。")
        return False, energy, False
    if energy is not None and energy < Gameplay.MIN_ENERGY["weekly"]:
        rt.log(f"深度突破双倍：当前活跃能量 {energy} 点，不足 {Gameplay.MIN_ENERGY['weekly']} 点，跳过。")
        return False, energy, False

    game = Gameplay(rt)
    done_runs = 0
    blessing_overflow = False
    completed_targets: list[str] = []
    finished_now, total_now = weekly_cal_count if weekly_cal_count is not None else (0, len(WEEKLY_TARGETS))
    for node, label in targets:
        if rt.stopped or done_runs >= quota:
            break
        if energy is not None and energy < game.MIN_ENERGY["weekly"]:
            break
        rt.log(f"限时双倍插队 · 深度突破：按优先设置尝试挑战「{label}」。")
        ok = game.realm(
            "weekly",
            maximize=False,
            entered=True,
            weekly_node=node,
            allow_exhausted=True,
            report_prefix="限时双倍 · ",
            report_task="double_weekly",
        )
        if not ok and (game.level_missing or game.weekly_quick_locked):
            if game.weekly_quick_locked:
                rt.log(f"深度突破双倍：「{label}」尚未首次通关，无法使用快速挑战，尝试下一个已勾选目标。")
            else:
                rt.log(f"深度突破双倍：未找到「{label}」，尝试下一个已勾选目标。")
            continue
        if game.energy_exhausted:
            break
        if ok:
            if game.weekly_quota_used:
                rt.log(f"深度突破双倍：「{label}」本周普通奖励次数已用完，尝试下一个已勾选目标。")
                continue
            completed_targets.append(node.rsplit("_", 1)[-1])
            done_runs += 1
            if weekly_cal_count is not None:
                finished_now = min(total_now, finished_now + 1)
            if energy is not None:
                energy = max(0, energy - game.MIN_ENERGY["weekly"])
            continue
        if game.blessing_overflow:
            blessing_overflow = True
            rt.log(f"深度突破双倍：「{label}」因祝福闪光数量超过容量上限未能领取，已停止本周双倍挑战。")
            break
        raise RuntimeError(f"深度突破双倍挑战「{label}」未确认完成")

    if weekly_cal_count is not None and completed_targets:
        _record_weekly_state(rt, finished_now, total_now, completed_targets)
    if done_runs == 0 and not blessing_overflow:
        rt.log("深度突破双倍：所选每周幻境目标本周已无剩余挑战次数或尚未解锁，跳过。")
    if not rt.stopped and not rt.ui.calendar():
        raise RuntimeError("深度突破双倍挑战后未能返回奇想日历")
    refreshed = Gameplay(rt).read_energy()
    return done_runs > 0, (refreshed if refreshed is not None else energy), blessing_overflow

def _run_double_jihua(
    rt,
    account: AccountState,
    crafting: dict,
    scoring: dict,
    config: dict,
    queue_goals: list[str],
    energy: int | None,
) -> tuple[bool, int | None]:
    jihua_goals = [goal for goal in queue_goals if goal in ("renewal", "crafting")]
    use_default, auto_fallback = material_mode_uses_default(config, "jihua")

    any_spent = False
    goal_satisfied = False
    inventory: dict[str, int] | None = None
    wardrobe_synced = False
    mat_defs = crafting.get("materials") or {}

    def _run_default_jihua(rem_double: int, cur_energy: int, mode_note: str) -> tuple[bool, int, bool]:
        target_label = expected_text((fields(rt.context, "MaaNikki_Jihua_Target") or {}).get("expected"), "闪亮泡泡")
        mid = JIHUA_LEVEL_IDS.get(target_label)
        meta = mat_defs.get(mid or "") or {}
        base_drop = int(meta.get("drop") or 0)
        max_afford = cur_energy // 10
        max_double = rem_double // 10
        runs = min(max_afford, max_double)
        if runs <= 0:
            return False, cur_energy, True
        use_max = runs >= max_afford
        rt.log(f"限时双倍插队 · 超级激化（{mode_note}）：目标「{target_label}」，挑战 {runs} 次（消耗 {runs * 10} 体力）。")
        ok, energy_after, run_flags = execute_material_run(rt, "jihua", target_label, runs, use_max)
        spent = max(0, cur_energy - energy_after)
        actual_runs = effective_realm_runs(spent, 10, ok, planned_runs=runs)
        if actual_runs <= 0:
            if ok and (run_flags["jihua_exhausted"] or run_flags["energy_exhausted"]):
                rt.log("超级激化双倍：当前无可继续激化的材料、活跃能量不足或已达今日上限，跳过。")
                return False, energy_after, True
            raise RuntimeError("超级激化双倍挑战未完成或未确认活跃能量消耗")
        gained = 0
        if mid and base_drop > 0:
            double_runs = min(actual_runs, rem_double // 10)
            normal_runs = max(0, actual_runs - double_runs)
            gained = double_runs * (base_drop * 2) + normal_runs * base_drop
            if gained > 0:
                record_accrual(account, mid, gained)
                record_material_history(account, crafting, scoring)
                rt.log(f"限时双倍插队 · 超级激化：获得 {meta.get('name', target_label)} +{gained}。")
        item_name = meta.get("name") or target_label
        try_record_adventure_entry(
            ROOT,
            rt,
            category="realm",
            task="double_jihua",
            title=f"限时双倍 · 素材激化（{target_label}）",
            detail=f"消耗 {spent} 活跃能量 · {actual_runs} 次",
            energy_spent=spent,
            runs=actual_runs,
            items={item_name: gained} if gained > 0 else {},
            meta={"energy_remaining": int(energy_after)} if energy_after is not None else None,
        )
        stop_further = bool(
            run_flags["jihua_material_capped"]
            or run_flags["jihua_exhausted"]
            or run_flags["energy_exhausted"]
        )
        return True, energy_after, stop_further

    for pass_idx in range(2):
        if rt.stopped:
            break
        if not rt.ui.realm("jihua"):
            raise RuntimeError("未能进入素材激化幻境页面")
        rem_double_energy, has_wb, page_energy = _read_stage_double_quota(rt, "jihua", expect_double=True)
        if page_energy is not None:
            energy = page_energy
        if not rem_double_energy or rem_double_energy < Gameplay.MIN_ENERGY["jihua"]:
            if pass_idx == 0:
                rt.log("超级激化双倍：今日双倍点数已用完或未确认双倍标识，跳过。")
            break
        if energy is None:
            if not rt.ui.calendar():
                raise RuntimeError("未能进入奇想日历读取活跃能量")
            energy = Gameplay(rt).read_energy()
            if energy is None:
                raise RuntimeError("无法读取当前活跃能量")
        if energy < Gameplay.MIN_ENERGY["jihua"]:
            rt.log(f"超级激化双倍：当前活跃能量 {energy} 点，不足 10 点，跳过。")
            break

        ready_goals: list[str] = []
        effective_default = use_default
        mode_note = "未开启材料计划，自动回退默认设置" if auto_fallback else "默认设置"
        if not effective_default:
            role_check = _read_account_readonly(account)
            ready_goals = [
                g for g in jihua_goals
                if goal_missing_baseline(g, role_check, crafting, scoring, realm="jihua", allow_tab2_init=False) is None
            ]
            if not ready_goals:
                effective_default = True
                mode_note = "尚未建立衣柜或背包记录，改用默认设置"

        if effective_default:
            spent_now, energy, stop_jihua = _run_default_jihua(rem_double_energy, energy, mode_note)
            if not spent_now:
                if stop_jihua:
                    goal_satisfied = True
                break
            any_spent = True
            if stop_jihua:
                goal_satisfied = True
        else:
            has_any_potential = any(
                goal_has_jihua_potential(goal, role_check, crafting, scoring)
                for goal in ready_goals
            )
            if inventory is None and has_any_potential:
                needed_mids = needed_material_map(ready_goals, role_check, crafting, scoring, realm="jihua")
                inventory = ensure_backpack_scanned(
                    rt,
                    account,
                    crafting,
                    needed_mids=needed_mids,
                    allow_init_scan=False,
                )
                record_material_history(account, crafting, scoring)
            finished: set[str] = set()
            while rem_double_energy >= 10 and energy >= 10 and not rt.stopped:
                role = _read_account_readonly(account)
                picked = None
                for goal in ready_goals:
                    deficits = (
                        jihua_goal_deficits(goal, role, inventory or {}, crafting, scoring, multiplier=2)
                        if has_any_potential
                        else []
                    )
                    if deficits:
                        picked = (goal, deficits[0])
                        break
                    if goal not in finished:
                        finished.add(goal)
                        if goal == "renewal" and renewal_source(role.get("materials") or {}) == "targets":
                            record_accrual(account, mark_glow_completed=True)
                if picked is None:
                    goal_satisfied = True
                    rt.log(
                        "超级激化双倍（智能选择）：所需泡泡、丝线与噗灵已备齐，停止继续消耗双倍点数。"
                        if any_spent
                        else "超级激化双倍（智能选择）：所选焕新／制衣目标的泡泡、丝线与噗灵已备齐，跳过本次双倍。"
                    )
                    break
                goal, (_, _, mid, meta, deficit) = picked
                base_drop = int(meta["drop"])
                runs_needed = math.ceil(deficit / (base_drop * 2))
                max_afford = energy // 10
                max_double = rem_double_energy // 10
                runs = min(runs_needed, max_afford, max_double)
                use_max = runs >= max_afford
                rt.log(
                    f"限时双倍插队 · 超级激化（{GOAL_LABELS[goal]}）：{meta['name']} 还差 {deficit}，"
                    f"挑战「{meta['level']}」{runs} 次（消耗 {runs * 10} 体力）。"
                )
                ok, energy_after, run_flags = execute_material_run(rt, "jihua", meta["level"], runs, use_max)
                spent = max(0, energy - energy_after)
                actual_runs = effective_realm_runs(spent, 10, ok, planned_runs=runs)
                if actual_runs <= 0:
                    if ok and (run_flags["jihua_exhausted"] or run_flags["energy_exhausted"]):
                        goal_satisfied = True
                        energy = energy_after
                        rt.log("超级激化双倍：当前无可继续激化的材料、活跃能量不足或已达今日上限，停止继续双倍激化。")
                        break
                    raise RuntimeError("超级激化双倍挑战未完成或未确认活跃能量消耗")
                double_runs = min(actual_runs, rem_double_energy // 10)
                normal_runs = max(0, actual_runs - double_runs)
                gained = double_runs * (base_drop * 2) + normal_runs * base_drop
                try_record_adventure_entry(
                    ROOT,
                    rt,
                    category="realm",
                    task="double_jihua",
                    title=f"限时双倍 · 素材激化（{meta['level']}）",
                    detail=f"{GOAL_LABELS[goal]}筹备：消耗 {spent} 活跃能量 · {actual_runs} 次",
                    energy_spent=spent,
                    runs=actual_runs,
                    items={meta["name"]: gained} if gained > 0 else {},
                    meta={"energy_remaining": int(energy_after)} if energy_after is not None else None,
                )
                if gained > 0:
                    inventory[mid] = int(inventory.get(mid, 0)) + gained
                    record_accrual(account, mid, gained)
                    record_material_history(account, crafting, scoring)
                    rt.log(f"限时双倍插队 · 超级激化：获得 {meta['name']} +{gained}（当前库存 {inventory[mid]}）。")
                rem_double_energy = max(0, rem_double_energy - double_runs * 10)
                energy = energy_after
                any_spent = True
                if (
                    run_flags["jihua_material_capped"]
                    or run_flags["jihua_exhausted"]
                    or run_flags["energy_exhausted"]
                ):
                    goal_satisfied = True
                    rt.log("超级激化双倍：可用激化材料已达持有上限，停止继续双倍激化。")
                    break

        if goal_satisfied or not has_wb or (energy is not None and energy < 10):
            break

    if not rt.stopped and not rt.ui.calendar():
        raise RuntimeError("超级激化双倍处理后未能返回奇想日历")
    return any_spent, energy


def _run_double_bless(
    rt,
    account: AccountState,
    config: dict,
    energy: int | None,
) -> tuple[bool, int | None, bool, bool]:
    bless_mode = config["bless_mode"]
    any_spent = False
    organized_once = False
    goal_satisfied = False
    blessing_overflow = False

    def _run_default_bless(rem_runs: int, cur_energy: int, *, mode_note: str) -> tuple[bool, int, bool]:
        target_label = expected_text((fields(rt.context, "MaaNikki_Bless_Level") or {}).get("expected"), "福鸣之井")
        cap = cur_energy // 40
        runs = min(rem_runs, cap)
        if runs <= 0:
            return False, cur_energy, False
        capped = None if runs >= cap else runs
        rt.log(f"限时双倍插队 · 灵感迸发（{mode_note}）：目标「{target_label}」，挑战 {runs} 次（消耗 {runs * 40} 体力）。")
        clone = rt.context.clone()
        child = Executors(clone)
        game = Gameplay(child)
        try:
            ok = game.realm(
                "bless",
                maximize=(capped is None),
                fixed_count=capped,
                allow_exhausted=True,
                return_page="calendar",
                record_report=False,
            )
        finally:
            rt.navigation_halted |= child.navigation_halted
        if not rt.stopped and not rt.ui.calendar():
            raise RuntimeError("灵感迸发双倍挑战后未能返回奇想日历")
        energy_after = Gameplay(rt).read_energy()
        if energy_after is not None and energy_after < cur_energy:
            spent_energy = cur_energy - energy_after
            actual_runs = max(1, spent_energy // 40)
            try_record_adventure_entry(
                ROOT,
                rt,
                category="realm",
                task="double_bless",
                title=f"限时双倍 · 祝福闪光（{target_label}）",
                detail=f"消耗 {spent_energy} 活跃能量 · {actual_runs} 次",
                energy_spent=spent_energy,
                runs=actual_runs,
                meta={"energy_remaining": int(energy_after)} if energy_after is not None else None,
            )
            return True, energy_after, bool(game.blessing_overflow)
        if game.blessing_overflow:
            rt.log("灵感迸发双倍：祝福闪光数量已超过容量上限，本次停止双倍祝福闪光挑战，请先清理或分解祝福闪光。")
            return False, (energy_after if energy_after is not None else cur_energy), True
        if not ok:
            raise RuntimeError("灵感迸发双倍挑战未确认完成")
        return False, (energy_after if energy_after is not None else cur_energy), False

    for pass_idx in range(2):
        if rt.stopped:
            break
        if not rt.ui.realm("bless"):
            raise RuntimeError("未能进入祝福闪光幻境页面")
        rem_runs, has_wb, page_energy = _read_stage_double_quota(rt, "bless", expect_double=True)
        if page_energy is not None:
            energy = page_energy
        if not rem_runs or rem_runs <= 0:
            if pass_idx == 0:
                rt.log("灵感迸发双倍：今日双倍次数已用完或未确认双倍标识，跳过。")
            break
        if energy is None:
            if not rt.ui.calendar():
                raise RuntimeError("未能进入奇想日历读取活跃能量")
            energy = Gameplay(rt).read_energy()
            if energy is None:
                raise RuntimeError("无法读取当前活跃能量")
        if energy < Gameplay.MIN_ENERGY["bless"]:
            rt.log(f"灵感迸发双倍：当前活跃能量 {energy} 点，不足 40 点，跳过。")
            break

        if bless_mode == "inherit_fallback":
            spent_now, energy, overflow_now = _run_default_bless(rem_runs, energy, mode_note="默认设置")
            any_spent |= spent_now
            if overflow_now:
                blessing_overflow = True
                break
        else:
            # Double priority only burns the bonus quota on embryos without scanning prefixes or upgrading.
            res = run_shared_bless_collection(
                rt,
                account,
                config,
                max_runs=rem_runs,
                full_workflow=False,
                organize_if_missing=False,
                organized_once=organized_once,
                farm_only_override=True,
                skip_prefix_scan=True,
                allow_always_organize=False,
                run_mode="double_bless",
            )
            organized_once = bool(res.get("organized_once"))
            status = res.get("status")
            if status == "complete":
                goal_satisfied = True
                rt.log("灵感迸发双倍（智能选择）：所选范围五星颜色已收齐，跳过本次双倍。")
                break
            if status == "warehouse_full":
                blessing_overflow = True
                rt.log("灵感迸发双倍：祝福闪光仓库已满，本次不刷取，待后续全收集清理后再处理。")
                break
            if status == "fallback":
                reason = res.get("reason")
                if reason == "no_organization":
                    note = "尚未建立祝福闪光仓库记录，不自动全仓整理"
                elif reason == "recovery_pending":
                    note = "存在待核对仓库恢复状态，不中断扫描，改用默认关卡"
                else:
                    note = "无可用缺色关卡，改用默认关卡"
                if not rt.stopped and not rt.ui.calendar():
                    raise RuntimeError("灵感迸发双倍回退默认前未能返回奇想日历")
                spent_now, energy, overflow_now = _run_default_bless(rem_runs, energy, mode_note=note)
                any_spent |= spent_now
                if overflow_now:
                    blessing_overflow = True
                    break
            else:
                if res.get("spent"):
                    any_spent = True
                if res.get("complete"):
                    goal_satisfied = True

                if not rt.stopped and not rt.ui.calendar():
                    raise RuntimeError("灵感迸发双倍挑战后未能返回奇想日历")
                refreshed = Gameplay(rt).read_energy()
                if refreshed is not None:
                    energy = refreshed

        if goal_satisfied or not has_wb or (energy is not None and energy < 40):
            break

    if not rt.stopped and not rt.ui.calendar():
        raise RuntimeError("灵感迸发双倍处理后未能返回奇想日历")
    return any_spent, energy, False, blessing_overflow


def _run_double_monster(
    rt,
    account: AccountState,
    crafting: dict,
    scoring: dict,
    config: dict,
    queue_goals: list[str],
    energy: int | None,
) -> tuple[bool, int | None]:
    monster_goals = [goal for goal in queue_goals if goal in ("renewal", "crafting")]
    use_default, auto_fallback = material_mode_uses_default(config, "monster")

    any_spent = False
    goal_satisfied = False
    inventory: dict[str, int] | None = None
    wardrobe_synced = False
    mat_defs = crafting.get("materials") or {}
    per_run = Gameplay.MIN_ENERGY["monster"]

    def _run_default_monster(rem: int, cur_energy: int, mode_note: str) -> tuple[bool, int]:
        target_label = expected_text((fields(rt.context, "MaaNikki_Monster_Level") or {}).get("expected"), "攀越")
        cap = cur_energy // per_run
        runs = min(rem, cap)
        if runs <= 0:
            return False, cur_energy
        use_max = runs >= cap
        rt.log(f"限时双倍插队 · 魔物试炼（{mode_note}）：目标「{target_label}」，挑战 {runs} 次（消耗 {runs * per_run} 体力）。")
        ok, energy_after, run_flags = execute_material_run(rt, "monster", target_label, runs, use_max)
        spent = max(0, cur_energy - energy_after)
        total_runs = effective_realm_runs(spent, per_run, ok, planned_runs=runs)
        if total_runs <= 0:
            if ok and run_flags["energy_exhausted"]:
                return False, energy_after
            raise RuntimeError("魔物试炼双倍挑战未完成或未确认活跃能量消耗")
        matches = [
            (k, m) for k, m in mat_defs.items()
            if m.get("realm") == "monster" and m.get("level") == target_label
        ]
        if len(matches) == 1:
            mid, meta = matches[0]
            base_drop = int(meta.get("drop") or 0)
            if base_drop > 0:
                double_runs = min(total_runs, rem)
                normal_runs = max(0, total_runs - double_runs)
                gained = double_runs * (base_drop * 2) + normal_runs * base_drop
                if gained > 0:
                    record_accrual(account, mid, gained)
                    record_material_history(account, crafting, scoring)
                    rt.log(f"限时双倍插队 · 魔物试炼：获得 {meta.get('name', target_label)} +{gained}。")
            else:
                gained = 0
        else:
            gained = 0
            meta = {}
        try_record_adventure_entry(
            ROOT,
            rt,
            category="realm",
            task="double_monster",
            title=f"限时双倍 · 魔物试炼（{target_label}）",
            detail=f"消耗 {spent} 活跃能量 · {total_runs} 次",
            energy_spent=spent,
            runs=total_runs,
            items={meta["name"]: gained} if meta.get("name") and gained > 0 else {},
            meta={"energy_remaining": int(energy_after)} if energy_after is not None else None,
        )
        return True, energy_after

    for pass_idx in range(2):
        if rt.stopped:
            break
        if not rt.ui.realm("monster"):
            raise RuntimeError("未能进入魔物试炼幻境页面")
        rem_runs, has_wb, page_energy = _read_stage_double_quota(rt, "monster", expect_double=True)
        if page_energy is not None:
            energy = page_energy
        if not rem_runs or rem_runs <= 0:
            if pass_idx == 0:
                rt.log("魔物试炼双倍：今日双倍次数已用完或未确认双倍标识，跳过。")
            break
        if energy is None:
            if not rt.ui.calendar():
                raise RuntimeError("未能进入奇想日历读取活跃能量")
            energy = Gameplay(rt).read_energy()
            if energy is None:
                raise RuntimeError("无法读取当前活跃能量")
        if energy < per_run:
            rt.log(f"魔物试炼双倍：当前活跃能量 {energy} 点，不足 {per_run} 点，跳过。")
            break

        ready_goals: list[str] = []
        effective_default = use_default
        mode_note = "未开启材料计划，自动回退默认设置" if auto_fallback else "默认设置"
        if not effective_default:
            role_check = _read_account_readonly(account)
            ready_goals = [
                g for g in monster_goals
                if goal_missing_baseline(g, role_check, crafting, scoring, realm="monster", allow_tab2_init=False) is None
            ]
            if not ready_goals:
                effective_default = True
                mode_note = "尚未建立衣柜或背包记录，改用默认设置"

        if effective_default:
            spent_now, energy = _run_default_monster(rem_runs, energy, mode_note)
            if not spent_now:
                break
            any_spent = True
        else:
            has_any_potential = any(
                goal_has_monster_potential(goal, role_check, crafting, scoring)
                for goal in ready_goals
            )
            if inventory is None and has_any_potential:
                needed_mids = needed_material_map(ready_goals, role_check, crafting, scoring, realm="monster")
                inventory = ensure_backpack_scanned(
                    rt,
                    account,
                    crafting,
                    needed_mids=needed_mids,
                    allow_init_scan=False,
                )
                record_material_history(account, crafting, scoring)
            while rem_runs > 0 and energy >= per_run and not rt.stopped:
                role = _read_account_readonly(account)
                picked = None
                for goal in ready_goals:
                    deficits = (
                        realm_goal_deficits(goal, role, inventory or {}, crafting, scoring, realm="monster", multiplier=2)
                        if has_any_potential
                        else []
                    )
                    if deficits:
                        picked = (goal, deficits[0])
                        break
                if picked is None:
                    goal_satisfied = True
                    rt.log(
                        "魔物试炼双倍（智能选择）：所需试炼晶石与魔物泡泡已备齐，停止继续消耗双倍次数。"
                        if any_spent
                        else "魔物试炼双倍（智能选择）：所选焕新／制衣目标的试炼素材已备齐，跳过本次双倍。"
                    )
                    break
                goal, (_, _, mid, meta, deficit) = picked
                base_drop = int(meta["drop"])
                runs_needed = math.ceil(deficit / (base_drop * 2))
                max_afford = energy // per_run
                runs = min(runs_needed, max_afford, rem_runs)
                use_max = runs >= max_afford
                rt.log(
                    f"限时双倍插队 · 魔物试炼（{GOAL_LABELS[goal]}）：{meta['name']} 还差 {deficit}，"
                    f"挑战「{meta['level']}」{runs} 次（消耗 {runs * per_run} 体力）。"
                )
                ok, energy_after, run_flags = execute_material_run(rt, "monster", meta["level"], runs, use_max)
                spent = max(0, energy - energy_after)
                total_runs = effective_realm_runs(spent, per_run, ok, planned_runs=runs)
                if total_runs <= 0:
                    if ok and run_flags["energy_exhausted"]:
                        energy = energy_after
                        break
                    raise RuntimeError("魔物试炼双倍挑战未完成或未确认活跃能量消耗")
                double_runs = min(total_runs, rem_runs)
                normal_runs = max(0, total_runs - double_runs)
                gained = double_runs * (base_drop * 2) + normal_runs * base_drop
                try_record_adventure_entry(
                    ROOT,
                    rt,
                    category="realm",
                    task="double_monster",
                    title=f"限时双倍 · 魔物试炼（{meta['level']}）",
                    detail=f"{GOAL_LABELS[goal]}筹备：消耗 {spent} 活跃能量 · {total_runs} 次",
                    energy_spent=spent,
                    runs=total_runs,
                    items={meta["name"]: gained} if gained > 0 else {},
                    meta={"energy_remaining": int(energy_after)} if energy_after is not None else None,
                )
                if gained > 0:
                    inventory[mid] = int(inventory.get(mid, 0)) + gained
                    record_accrual(account, mid, gained)
                    record_material_history(account, crafting, scoring)
                    rt.log(f"限时双倍插队 · 魔物试炼：获得 {meta['name']} +{gained}（当前库存 {inventory[mid]}）。")
                rem_runs = max(0, rem_runs - double_runs)
                energy = energy_after
                any_spent = True

        if goal_satisfied or not has_wb or (energy is not None and energy < per_run):
            break

    if not rt.stopped and not rt.ui.calendar():
        raise RuntimeError("魔物试炼双倍处理后未能返回奇想日历")
    return any_spent, energy


def run_double_priority(rt) -> DoubleRunSummary:
    """Detect active 2x realm events and consume eligible bonuses before the normal queue."""
    summary = DoubleRunSummary()
    config = load_realm_policy(rt)
    enabled_types = config["types"]
    if not config["enabled"] or not enabled_types:
        return summary

    queue_goals = config["queue_goals"]
    organize = config["organize"]
    account = AccountState.for_runtime(ROOT, rt)
    role = _read_account_readonly(account)
    crafting, scoring = load_catalogs()

    candidates: set[str] = set()
    if "weekly" in enabled_types and any(
        (rt.context.get_node_data(node) or {}).get("enabled", False) for node, _ in WEEKLY_TARGETS
    ):
        candidates.add("weekly")
    for kind in ("jihua", "monster"):
        if kind in enabled_types and _has_material_candidate(kind, config, role, crafting, scoring):
            candidates.add(kind)
    if "bless" in enabled_types:
        if config["bless_mode"] == "inherit_fallback" or glow_shortfall(rt, role, "auto"):
            candidates.add("bless")

    if not candidates:
        rt.log("限时双倍插队：所勾选双倍活动的目标已备齐或尚未具备计算数据，跳过双倍检查。")
        return summary

    if not rt.ui.calendar():
        raise RuntimeError("未能进入奇想日历检查限时双倍活动")
    energy = Gameplay(rt).read_energy()
    if energy is None:
        raise RuntimeError("无法读取当前活跃能量")

    weekly_cal_count = None
    if "weekly" in candidates:
        weekly_cal_count = read_weekly_count(rt)
        if weekly_cal_count is None:
            image = rt.frame()
            if rt.hit("MaaNikki_CalendarReady", image=image) and rt.text(
                [860, 175, 290, 60], "尚未解锁|未解锁", image=image
            ):
                candidates.discard("weekly")
        elif weekly_cal_count[0] >= weekly_cal_count[1]:
            _record_weekly_state(rt, weekly_cal_count[0], weekly_cal_count[1])
            candidates.discard("weekly")

    candidates = {kind for kind in candidates if energy >= Gameplay.MIN_ENERGY[kind]}
    if not candidates:
        return summary

    if not rt.ui.realm_overview():
        raise RuntimeError("未能打开幻境挑战总览检查双倍标识")
    overview = rt.capture()
    badged = overview_double_badges(rt, overview, candidates)
    active_kinds = [kind for kind in DOUBLE_EXEC_ORDER if kind in badged]
    if not active_kinds:
        rt.log("限时双倍插队：当前没有待刷的可参与双倍幻境，按刷取顺序继续。", detail=True)
        rt.ui.calendar()
        return summary

    labels = {"weekly": "深度突破", "jihua": "超级激化", "bless": "灵感迸发", "monster": "魔物试炼"}
    rt.log("限时双倍插队：检测到 " + "、".join(labels[k] for k in active_kinds) + " 双倍标识，优先核对并处理。")

    for kind in active_kinds:
        if rt.stopped:
            break
        if energy is not None and energy < Gameplay.MIN_ENERGY[kind]:
            continue
        spent_now = False
        if kind == "weekly":
            spent_now, energy, overflow_now = _run_double_weekly(rt, config, energy, weekly_cal_count)
            summary.blessing_overflow |= overflow_now
        elif kind == "jihua":
            spent_now, energy = _run_double_jihua(rt, account, crafting, scoring, config, queue_goals, energy)
        elif kind == "bless":
            if summary.blessing_overflow:
                rt.log("灵感迸发双倍：祝福闪光数量已超过容量上限，跳过双倍祝福闪光挑战。")
                continue
            spent_now, energy, col_used, overflow_now = _run_double_bless(rt, account, config, energy)
            summary.collection_used |= col_used
            summary.blessing_overflow |= overflow_now
        elif kind == "monster":
            spent_now, energy = _run_double_monster(rt, account, crafting, scoring, config, queue_goals, energy)
        if spent_now:
            summary.spent = True
            summary.last_kind = kind
            run_state.update_realm(rt, kind=kind, collection=summary.collection_used)

    if not rt.stopped:
        rt.ui.calendar()
        refreshed = Gameplay(rt).read_energy()
        if refreshed is not None:
            energy = refreshed
    summary.remaining_energy = energy
    return summary


register_service("realm.shared_bless_collection", run_shared_bless_collection)
