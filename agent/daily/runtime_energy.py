"""Shared realm policy, double-reward quota OCR, and Zhaoxi energy supplement logic."""
from __future__ import annotations

import re

import cv2
import numpy as np

from account_state import AccountState
from client_config import node_action_params as parameters
from collection.realm_goals import GOAL_LABELS, parse_realm_queue
from collection.statistics import is_enabled as stats_enabled
from core.hooks import get_service
from .gameplay import Gameplay
from .settings import ROOT
from .ui import expected_text, fields

# 720p crops for WBP_Challenge_Entrance_Item_V2.DoubleTag in RealmOverview.
OVERVIEW_BADGE_ROIS = {
    "jihua": [995, 472, 135, 55],
    "bless": [350, 472, 135, 55],
    "monster": [220, 212, 145, 60],
    "weekly": [1122, 218, 135, 55],
}

# 720p crops for WBP_Challenge_Stage_Main_V2_PC RightTop quota banner & button DoubleTag.
STAGE_QUOTA_ROI = [400, 12, 708, 56]
STAGE_ENERGY_ROI = [1100, 15, 150, 50]
STAGE_BUTTON_DOUBLE_ROI = [680, 580, 530, 75]

DOUBLE_EXEC_ORDER = ("weekly", "jihua", "bless", "monster")
JIHUA_LEVEL_IDS = {
    "闪亮泡泡": "50361309",
    "丝线": "3448636403",
    "纯真丝线": "3448636403",
    "噗灵": "992617511",
}

_PRIMARY_PATTERNS = {
    "jihua": (
        r"(?:今日剩[余餘]?高倍活跃能量|今日剩[余餘]?超级激化(?:活跃能量)?点数?|超级激化)[^\d]{0,16}(\d+)\s*[/／]\s*(\d+)",
        r"今日点数已用完|今日高倍活跃能量已用完|高倍活跃能量已用完",
    ),
    "bless": (
        r"(?:今日剩[余餘]?高倍(?:奖励)?次数|今日剩[余餘]?双倍(?:奖励)?次数|今日剩[余餘]?灵感迸发(?:奖励)?次数|今日剩[余餘]?次数|灵感迸发)[^\d]{0,16}(\d+)\s*[/／]\s*(\d+)",
        r"今日(?:高倍|双倍)?次数已用完",
    ),
    "monster": (
        r"(?:今日剩[余餘]?高倍(?:奖励)?次数|今日剩[余餘]?双倍(?:奖励)?次数|今日剩[余餘]?次数|魔物试炼|双倍|每日|限时)[^\d]{0,16}(\d+)\s*[/／]\s*(\d+)",
        r"今日(?:高倍|双倍)?次数已用完",
    ),
    "weekly": (
        r"(?:本周剩[余餘]?高倍(?:奖励)?次数|本周剩[余餘]?双倍(?:奖励)?次数|本周剩[余餘]?深度突破(?:奖励)?次数|本周剩[余餘]?次数|深度突破)[^\d]{0,16}(\d+)\s*[/／]\s*(\d+)",
        r"本周(?:高倍|双倍)?次数已用完",
    ),
}
_WB_PATTERNS = {
    "jihua": r"回流剩[余餘]?双倍(?:活跃)?能量[^\d]{0,16}(\d+)\s*[/／]\s*(\d+)",
    "bless": r"回流剩[余餘]?双倍(?:奖励)?次数[^\d]{0,16}(\d+)\s*[/／]\s*(\d+)",
    "monster": r"回流剩[余餘]?双倍(?:奖励)?次数[^\d]{0,16}(\d+)\s*[/／]\s*(\d+)",
    "weekly": r"回流剩[余餘]?双倍(?:奖励)?次数[^\d]{0,16}(\d+)\s*[/／]\s*(\d+)",
}


def load_realm_policy(rt) -> dict:
    """Shared realm target policy used by double-reward priority and Zhaoxi daily energy fill."""
    context = rt.context
    opt = parameters(context, "MaaNikki_Double_Option")
    enabled = opt.get("enabled", True) is not False
    types = {
        kind
        for kind, suffix in (
            ("jihua", "Jihua"),
            ("bless", "Bless"),
            ("monster", "Monster"),
            ("weekly", "Weekly"),
        )
        if (context.get_node_data(f"MaaNikki_Double_Type_{suffix}") or {}).get("enabled", False)
    }
    raw_reserve = parameters(context, "MaaNikki_Pursuit_ReserveBlingOption").get("amount", 0)
    try:
        reserve_bling = max(0, int(str(raw_reserve or 0).strip().replace(",", "")))
    except (ValueError, TypeError):
        reserve_bling = 0
    return {
        "enabled": enabled,
        "types": types,
        "jihua_mode": str(opt.get("jihua_mode", "follow_deficit")),
        "bless_mode": str(opt.get("bless_mode", "glow_pursuit")),
        "monster_mode": str(opt.get("monster_mode", "follow_deficit")),
        "weekly_priority": str(opt.get("weekly_priority", "Qiggeda")),
        "queue_goals": parse_realm_queue(parameters(context, "MaaNikki_RealmQueue").get("order")),
        "organize": parameters(context, "MaaNikki_Pursuit_OrganizeOption").get("mode", "auto"),
        "workflow": parameters(context, "MaaNikki_Pursuit_WorkflowOption").get("mode", "managed"),
        "reserve_bling": reserve_bling,
        "decompose": parameters(context, "MaaNikki_Pursuit_DecomposeOption").get("enabled") is True,
        "share_stats": stats_enabled(
            ROOT,
            parameters(context, "MaaNikki_Pursuit_StatsOption").get("enabled") is not False,
        ),
    }


def material_mode_uses_default(config: dict, kind: str) -> tuple[bool, bool]:
    """Return ``(use_default, auto_fallback)`` for Jihua / Monster strategy."""
    mode_key = "jihua_mode" if kind == "jihua" else "monster_mode"
    if config.get(mode_key) == "inherit_fallback":
        return True, False
    if not any(g in ("renewal", "crafting") for g in (config.get("queue_goals") or ())):
        return True, True
    return False, False


def overview_double_badges(rt, frame: np.ndarray | None, kinds=DOUBLE_EXEC_ORDER) -> set[str]:
    if frame is None:
        return set()
    return {
        kind
        for kind in kinds
        if kind in OVERVIEW_BADGE_ROIS and _badge_present(rt, frame, OVERVIEW_BADGE_ROIS[kind])
    }


def _crop_upscaled(frame: np.ndarray, roi: list[int], scale: float = 3.0, pad: int = 12) -> np.ndarray | None:
    x, y, w, h = roi
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(frame.shape[1], x + w), min(frame.shape[0], y + h)
    if x1 <= x0 or y1 <= y0:
        return None
    patch = frame[y0:y1, x0:x1]
    up = cv2.resize(patch, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    return cv2.copyMakeBorder(up, pad, pad, pad, pad, cv2.BORDER_REPLICATE)


def _badge_present(rt, frame: np.ndarray | None, roi: list[int], *, ocr_only: bool = False) -> bool:
    if frame is None:
        return False
    padded = _crop_upscaled(frame, roi, scale=3.0, pad=12)
    if padded is None:
        return False
    res = rt.recognize(
        "MaaNikki_Daily_OCR",
        {"roi": [0, 0, padded.shape[1], padded.shape[0]], "expected": r"[234]\s*倍|双\s*倍"},
        image=padded,
    )
    if res and res.hit:
        return True
    if ocr_only:
        return False
    x, y, w, h = roi
    patch = frame[max(0, y):min(frame.shape[0], y + h), max(0, x):min(frame.shape[1], x + w)]
    if patch.size == 0:
        return False
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    pill_bg = cv2.inRange(hsv, np.array([2, 75, 150], dtype=np.uint8), np.array([24, 255, 255], dtype=np.uint8))
    if cv2.countNonZero(pill_bg) / pill_bg.size < 0.16:
        return False
    white_text = cv2.inRange(hsv, np.array([0, 0, 210], dtype=np.uint8), np.array([180, 55, 255], dtype=np.uint8))
    return int(cv2.countNonZero(white_text)) >= 40


def _ocr_upscaled_line(rt, frame: np.ndarray | None, roi: list[int]) -> str:
    if frame is None:
        return ""
    padded = _crop_upscaled(frame, roi, scale=2.0, pad=10)
    if padded is not None:
        txt = rt.text([0, 0, padded.shape[1], padded.shape[0]], expected=".+", image=padded)
        if txt:
            return txt
    return rt.text(roi, expected=".+", image=frame) or ""


def _parse_stage_double_text(kind: str, text: str) -> tuple[int | None, bool]:
    """Return (remaining_quota_for_active_tier, has_secondary_welcomeback_after)."""
    p_regex, exhausted_re = _PRIMARY_PATTERNS[kind]
    p_match = re.search(p_regex, text)
    primary_rem: int | None = None
    if p_match:
        cur, cap = map(int, p_match.groups())
        if 0 <= cur <= cap and cap > 0:
            primary_rem = cur
    elif re.search(exhausted_re, text):
        primary_rem = 0

    wb_match = re.search(_WB_PATTERNS[kind], text)
    wb_rem: int | None = None
    if wb_match:
        cur, cap = map(int, wb_match.groups())
        if 0 <= cur <= cap and cap > 0:
            wb_rem = cur

    if primary_rem is not None and primary_rem > 0:
        return primary_rem, bool(wb_rem and wb_rem > 0)
    if wb_rem is not None:
        return wb_rem, False
    if primary_rem == 0:
        return 0, False
    return None, False


def _read_stage_energy(rt, frame: np.ndarray | None) -> int | None:
    if frame is None:
        return None
    raw = rt.text(STAGE_ENERGY_ROI, image=frame) or ""
    m = re.search(r"(\d+)\s*[/／]\s*(\d+)", raw)
    if not m:
        return None
    cur, total = map(int, m.groups())
    return cur if 0 <= cur <= 9999 and 0 < total <= 9999 else None


def _read_stage_double_quota(
    rt,
    kind: str,
    *,
    expect_double: bool = False,
) -> tuple[int | None, bool, int | None]:
    """Read (remaining_double_quota, has_more_wb, current_energy) on an active Stage page."""
    frame = None
    energy = None
    max_attempts = 10 if expect_double else 2
    interval = 0.4 if expect_double else 0.35
    for attempt in range(max_attempts):
        if attempt > 0 and not rt.pause(interval):
            break
        frame = rt.capture()
        if frame is None:
            break
        if energy is None:
            energy = _read_stage_energy(rt, frame)
        top_text = _ocr_upscaled_line(rt, frame, STAGE_QUOTA_ROI)
        quota, has_wb = _parse_stage_double_text(kind, top_text)
        if quota is not None:
            return quota, has_wb, energy
    if frame is not None and _badge_present(rt, frame, STAGE_BUTTON_DOUBLE_ROI, ocr_only=True):
        return (10 if kind == "jihua" else 1), False, energy
    return None, False, energy


read_stage_double_quota = _read_stage_double_quota


def run_energy_supplement(rt, card, preferred, overrides, *, cache=None, executors_cls=None):
    """Supplement one Zhaoxi energy realm card using active policy & material deficit goals."""
    if card.rule.key == "energy":
        rt.log("累计活跃能量条件不在朝夕中额外增加挑战次数。")
        return False
    kind = card.rule.key
    clone = rt.context.clone()
    if overrides and not clone.override_pipeline(overrides):
        rt.log("幻境设置未能应用，本次不消耗活跃能量。")
        return False
    # Supplement a specific realm card with its default minimum, never Max.
    factory = executors_cls or type(rt)
    child = factory(clone)
    game = Gameplay(child)
    policy = load_realm_policy(child)
    account = AccountState.for_runtime(ROOT, child)
    state = cache if cache is not None else {}

    try:
        if kind == "bless":
            if policy["bless_mode"] == "glow_pursuit":
                run_shared_bless = get_service("realm.shared_bless_collection")
                if run_shared_bless is None:
                    raise RuntimeError("祝福闪光共享刷取服务尚未注册，请确认已加载 action.double_rewards。")
                res = run_shared_bless(
                    child,
                    account,
                    policy,
                    max_runs=1,
                    full_workflow=False,
                    organize_if_missing=False,
                    farm_only_override=True,
                    skip_prefix_scan=True,
                    allow_always_organize=False,
                    run_mode="zhaoxi_bless",
                )
                status = res.get("status")
                if status == "spent":
                    child.ui.calendar()
                    return True
                if status == "energy_exhausted":
                    game.exhausted(False)
                    child.ui.calendar()
                    return False
                if status == "warehouse_full":
                    child.ui.calendar()
                    return False
                if status == "complete":
                    child.log("朝夕心愿补分 · 祝福闪光：所选范围五星颜色已收齐，改刷默认「祝福闪光关卡」。")
                elif res.get("reason") == "no_organization":
                    child.log("朝夕心愿补分 · 祝福闪光：尚未建立祝福闪光仓库记录，改刷默认「祝福闪光关卡」（不中断全仓扫描）。")
                elif res.get("reason") == "recovery_pending":
                    child.log("朝夕心愿补分 · 祝福闪光：存在待核对仓库恢复状态，改刷默认「祝福闪光关卡」（不中断全仓扫描）。")
                else:
                    child.log("朝夕心愿补分 · 祝福闪光：未找到可用的缺色关卡，改刷默认「祝福闪光关卡」。")
            else:
                child.log("朝夕心愿补分 · 祝福闪光（使用默认设置）：挑战默认「祝福闪光关卡」。", detail=True)
            return game.realm("bless", maximize=False, return_page="calendar")

        if kind in ("jihua", "monster"):
            from collection.material_pursuit import (
                goal_missing_baseline,
                load_catalogs,
                pick_realm_material_deficit,
                record_accrual,
                record_material_history,
            )

            use_default, auto_fallback = material_mode_uses_default(policy, kind)
            crafting, scoring = load_catalogs()
            inv = state.get("inventory")
            synced = bool(state.get("wardrobe_synced"))
            picked = None
            missing_baseline = False
            if not use_default:
                role_now = account.load()
                ready_goals = [
                    g for g in policy["queue_goals"]
                    if goal_missing_baseline(g, role_now, crafting, scoring, realm=kind, allow_tab2_init=False) is None
                ]
                if not ready_goals:
                    missing_baseline = True
                else:
                    picked, inv, synced, _ = pick_realm_material_deficit(
                        child,
                        account,
                        kind,
                        ready_goals,
                        inventory=inv,
                        multiplier=1,
                        wardrobe_synced=True,
                        crafting=crafting,
                        scoring=scoring,
                        allow_scan=False,
                    )
                    state["inventory"] = inv
                    state["wardrobe_synced"] = synced

            mid = None
            meta = None
            level_name = None
            mat_defs = crafting.get("materials") or {}
            if picked:
                goal, mid, meta, deficit = picked
                level_name = str(meta["level"])
                if kind == "jihua":
                    if not clone.override_pipeline({
                        "MaaNikki_Jihua_Target": {"expected": level_name},
                        "MaaNikki_Jihua_TargetRetry": {"expected": level_name},
                    }):
                        raise RuntimeError("素材激化目标设置未能应用")
                    child.log(
                        f"朝夕心愿补分 · 素材激化（{GOAL_LABELS[goal]}）：{meta['name']} 还差 {deficit}，挑战「{level_name}」1 次。"
                    )
                else:
                    if not clone.override_pipeline({
                        "MaaNikki_Monster_Level": {"expected": re.escape(level_name)},
                    }):
                        raise RuntimeError("魔物试炼关卡设置未能应用")
                    child.log(
                        f"朝夕心愿补分 · 魔物试炼（{GOAL_LABELS[goal]}）：{meta['name']} 还差 {deficit}，挑战「{level_name}」1 次。"
                    )
            else:
                if auto_fallback:
                    if kind == "jihua":
                        child.log("朝夕心愿补分 · 素材激化：未开启材料计划，自动回退默认「素材激化奖励」。")
                    else:
                        child.log("朝夕心愿补分 · 魔物试炼：未开启材料计划，自动回退默认「魔物试炼关卡」。")
                elif missing_baseline:
                    if kind == "jihua":
                        child.log("朝夕心愿补分 · 素材激化：尚未建立本地衣柜或背包记录，改用默认「素材激化奖励」（不中断扫描）。")
                    else:
                        child.log("朝夕心愿补分 · 魔物试炼：尚未建立本地衣柜或背包记录，改用默认「魔物试炼关卡」（不中断扫描）。")
                elif not use_default:
                    if kind == "jihua":
                        child.log("朝夕心愿补分 · 素材激化：所选焕新／制衣目标材料已备齐，改刷默认「素材激化奖励」。")
                    else:
                        child.log("朝夕心愿补分 · 魔物试炼：所选焕新／制衣目标试炼素材已备齐，改刷默认「魔物试炼关卡」。")
                if kind == "jihua":
                    level_name = expected_text((fields(clone, "MaaNikki_Jihua_Target") or {}).get("expected"), "闪亮泡泡")
                    mid = JIHUA_LEVEL_IDS.get(level_name)
                    meta = mat_defs.get(mid or "") if mid else None
                else:
                    level_name = expected_text((fields(clone, "MaaNikki_Monster_Level") or {}).get("expected"), "")
                    matches = [
                        (k, m) for k, m in mat_defs.items()
                        if m.get("realm") == "monster" and m.get("level") == level_name
                    ]
                    if len(matches) == 1:
                        mid, meta = matches[0]

            double_rem = None
            entered = False
            if kind == "jihua":
                if not child.ui.realm("jihua"):
                    return False
                entered = True
                double_rem, _, stage_energy = read_stage_double_quota(child, "jihua")
                if stage_energy is not None and stage_energy < game.MIN_ENERGY["jihua"]:
                    game.exhausted(False, stage_energy)
                    child.ui.calendar()
                    return False

            ok = game.realm(kind, maximize=False, entered=entered, return_page="calendar")
            if entered and not child.stopped and not child.ui.calendar():
                child.log("未能返回后续步骤需要的页面，本项停止。")
                ok = False
            if ok and mid:
                meta = meta or mat_defs.get(mid) or {}
                base_drop = int(meta.get("drop") or 0)
                if base_drop > 0:
                    mult = 2 if (kind == "jihua" and double_rem and double_rem >= 10) else 1
                    gained = base_drop * mult
                    record_accrual(account, mid, gained)
                    if isinstance(state.get("inventory"), dict):
                        state["inventory"][mid] = int(state["inventory"].get(mid, 0)) + gained
                    record_material_history(account, crafting, scoring)
                    child.log(
                        f"朝夕心愿补分 · {'素材激化' if kind == 'jihua' else '魔物试炼'}：获得 {meta.get('name', level_name or mid)} +{gained}。"
                    )
            return ok

        return game.realm(kind, maximize=False, return_page="calendar")
    finally:
        rt.navigation_halted |= child.navigation_halted
        exhausted = bool(game.energy_exhausted or game.jihua_exhausted)
        rt.last_energy_exhausted = exhausted
        rt.energy_exhausted = getattr(rt, "energy_exhausted", False) or exhausted
