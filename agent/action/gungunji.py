"""On-demand Surprise-O-Matic (惊喜滚滚机) auto-pull action with bling safety guard."""
from __future__ import annotations

import re
from typing import Any

from maa.custom_action import CustomAction

from daily.modal_handlers import REWARD_BLANK_CLICK_TARGET, dismiss_gungunji_reveal_step
from daily.runtime import Runtime, parameters
from registration import agent_action
from task_control import TaskStopped, task_time as time

# ---------------------------------------------------------------------------
# 1280x720 UI layout constants (calibrated against 3.0 Gungunji screenshots)
# ---------------------------------------------------------------------------
HEADER_ROI = [60, 10, 180, 48]
BLING_ROI = [1120, 10, 150, 42]
SINGLE_PULL_ROI = [280, 590, 220, 58]
SINGLE_COST_ROI = [330, 555, 135, 38]
TEN_PULL_ROI = [775, 590, 220, 58]
TEN_COST_ROI = [820, 555, 150, 38]
DAILY_REMAIN_ROI = [960, 662, 315, 42]
SKIP_ALL_ROI = [1080, 10, 198, 60]
SKIP_ROI = [1120, 660, 155, 52]
CONTINUE_ROI = [1000, 662, 275, 48]
CONGRATS_ROI = [540, 155, 200, 60]
MODAL_ROI = [340, 175, 600, 380]
INTERACT_PROMPT_ROI = [660, 290, 190, 90]

# Merged band ROIs to collapse 6-9 serial per-ROI OCR calls per frame into 1-3 passes.
TOP_BAND_ROI = [50, 8, 1228, 66]          # HEADER_ROI + BLING_ROI + SKIP_ALL_ROI
MID_BAND_ROI = [330, 150, 620, 410]       # CONGRATS_ROI + MODAL_ROI + INTERACT_PROMPT_ROI
BOTTOM_BAND_ROI = [275, 550, 1005, 165]   # SINGLE/TEN_COST + SINGLE/TEN_PULL + DAILY_REMAIN + SKIP + CONTINUE

# Safe blank point away from both 滚动一次 (x=388, y=617) and 滚动十次 (x=880, y=617).
SAFE_BLANK_CLICK = (640, 120)

DEFAULT_TEN_COST = 200_000
DEFAULT_SINGLE_COST = 20_000

_RE_HEADER = re.compile(r"惊喜滚滚机|滚滚机")
_RE_TEN_PULL = re.compile(r"滚动十次|十连|10\s*次")
_RE_SINGLE_PULL = re.compile(r"滚动一次|单抽|1\s*次")
_RE_FREE = re.compile(r"免费|免費")
_RE_DAILY_REMAIN = re.compile(r"今日剩[余餘]?滚动次数[：:]\s*(\d+)\s*/\s*(\d+)")
_RE_SKIP_ALL = re.compile(r"跳过全部|跳過全部")
_RE_SKIP = re.compile(r"跳过|跳過")
_RE_CONTINUE = re.compile(r"空白[区區]域[继繼][续續]|点击空白|点[击擊]任意")
_RE_CONGRATS = re.compile(r"恭喜[获獲]得")
_RE_EMPTY_POOL = re.compile(r"已抽完|已集齐|已全部获得|奖池已空|暂无可抽取|已售罄")
_RE_INSUFFICIENT = re.compile(r"噗灵不足|噗靈不足|货币不足|余额不足")
_RE_CONFIRM = re.compile(r"^确认$|^確認$|^确定$|^知道了$")
_RE_INTERACT = re.compile(r"启动|啟動|惊喜滚滚机|滚滚机")


def _parse_bling(raw: str | None) -> int | None:
    """Parse an OCR'd bling counter string such as '1887626' or '125.4万'."""
    if not raw:
        return None
    cleaned = re.sub(r"[\s,，]", "", raw).upper().replace("O", "0")
    m = re.search(r"(\d+(?:\.\d+)?)\s*([万W]?)", cleaned)
    if not m:
        return None
    val = float(m.group(1))
    if m.group(2) in ("万", "W"):
        val *= 10_000
    return int(round(val))


def _rect_xywh(box) -> tuple[int, int, int, int] | None:
    """Extract (x, y, w, h) from a MaaFramework Rect or 4-element sequence."""
    if box is None:
        return None
    if all(hasattr(box, attr) for attr in ("x", "y", "w", "h")):
        return int(box.x), int(box.y), int(box.w), int(box.h)
    try:
        vals = tuple(int(v) for v in box)
    except TypeError:
        return None
    return vals[:4] if len(vals) >= 4 else None


def _box_center(box) -> tuple[int, int] | None:
    xywh = _rect_xywh(box)
    if xywh is None:
        return None
    x, y, w, h = xywh
    return int(x + w / 2), int(y + h / 2)


def _find_text_box(rt: Runtime, roi: list[int], pattern: re.Pattern[str], frame=None):
    res = rt.recognize("MaaNikki_Daily_OCR", {"roi": roi, "expected": pattern.pattern}, image=frame)
    if res and res.hit and getattr(res, "box", None):
        best = getattr(res, "best_result", None)
        return res.box, (getattr(best, "text", "") if best else "") or ""
    return None, ""


def _ocr_band_rows(rt: Runtime, roi: list[int], frame=None) -> list[tuple[tuple[int, int, int, int], str]]:
    """Run one OCR pass over a merged band ROI and return [((x, y, w, h), text), ...]."""
    res = rt.recognize("MaaNikki_Daily_OCR", {"roi": roi, "expected": ".+"}, image=frame)
    if not res or not res.hit:
        return []
    raw_rows = (
        getattr(res, "filtered_results", None)
        or getattr(res, "all_results", None)
        or ([res.best_result] if getattr(res, "best_result", None) is not None else [])
    )
    out: list[tuple[tuple[int, int, int, int], str]] = []
    for item in raw_rows:
        if item is None:
            continue
        text = str(getattr(item, "text", "") or "").strip()
        xywh = _rect_xywh(getattr(item, "box", None))
        if text and xywh is not None:
            out.append((xywh, text))
    return out


def _in_roi(xywh: tuple[int, int, int, int], roi: list[int], pad: int = 6) -> bool:
    cx = xywh[0] + xywh[2] * 0.5
    cy = xywh[1] + xywh[3] * 0.5
    rx, ry, rw, rh = roi
    return (rx - pad) <= cx <= (rx + rw + pad) and (ry - pad) <= cy <= (ry + rh + pad)


def _match_in_rows(
    rows: list[tuple[tuple[int, int, int, int], str]],
    roi: list[int],
    pattern: re.Pattern[str],
    pad: int = 6,
) -> tuple[tuple[int, int, int, int] | None, str]:
    for xywh, text in rows:
        if _in_roi(xywh, roi, pad=pad) and pattern.search(text):
            return xywh, text
    return None, ""


def _join_in_rows(
    rows: list[tuple[tuple[int, int, int, int], str]],
    roi: list[int],
    pad: int = 6,
) -> str:
    hits = [(xywh[0], text) for xywh, text in rows if _in_roi(xywh, roi, pad=pad)]
    hits.sort(key=lambda item: item[0])
    return "".join(text for _, text in hits)


@agent_action("nikki.gungunji")
class GungunjiAction(CustomAction):
    """Run guarded repeated pulls on any Surprise-O-Matic (1.0 / 2.0 / 3.0)."""

    def _read_options(self, context) -> dict[str, Any]:
        mode_raw = str(parameters(context, "MaaNikki_Gungunji_PullMode").get("value", "ten")).lower()
        pull_mode = "single" if mode_raw == "single" else "ten"
        try:
            max_pulls = max(1, int(parameters(context, "MaaNikki_Gungunji_MaxPulls").get("value", 10)))
        except (TypeError, ValueError):
            max_pulls = 10
        try:
            reserve_bling = max(
                0,
                int(str(parameters(context, "MaaNikki_Gungunji_ReserveBling").get("value", 1_000_000)).replace(",", "")),
            )
        except (TypeError, ValueError):
            reserve_bling = 1_000_000
        return {
            "pull_mode": pull_mode,
            "max_pulls": max_pulls,
            "reserve_bling": reserve_bling,
            "default_cost": DEFAULT_SINGLE_COST if pull_mode == "single" else DEFAULT_TEN_COST,
        }

    def _read_bling(self, rt: Runtime, frame=None) -> int | None:
        raw = rt.text(BLING_ROI, expected=r"[\d,，.万W]+", image=frame)
        return _parse_bling(raw)

    def _read_pull_cost(self, rt: Runtime, pull_mode: str, default_cost: int, frame=None) -> int:
        roi = SINGLE_COST_ROI if pull_mode == "single" else TEN_COST_ROI
        raw = rt.text(roi, expected=".+", image=frame) or ""
        if _RE_FREE.search(raw):
            return 0
        parsed = _parse_bling(raw)
        if parsed is not None and 0 < parsed <= 500_000:
            return parsed
        return default_cost

    def _read_daily_remaining(self, rt: Runtime, frame=None) -> int | None:
        raw = rt.text(DAILY_REMAIN_ROI, expected=".+", image=frame) or ""
        m = _RE_DAILY_REMAIN.search(raw)
        if not m:
            return None
        return int(m.group(1))

    def _detect_pull_button(self, rt: Runtime, pull_mode: str, frame=None):
        roi = SINGLE_PULL_ROI if pull_mode == "single" else TEN_PULL_ROI
        pattern = _RE_SINGLE_PULL if pull_mode == "single" else _RE_TEN_PULL
        return _find_text_box(rt, roi, pattern, frame)

    def _is_main_screen(self, rt: Runtime, frame=None) -> bool:
        top_rows = _ocr_band_rows(rt, TOP_BAND_ROI, frame)
        if not _match_in_rows(top_rows, HEADER_ROI, _RE_HEADER)[0]:
            return False
        bottom_rows = _ocr_band_rows(rt, BOTTOM_BAND_ROI, frame)
        return bool(
            _match_in_rows(bottom_rows, TEN_PULL_ROI, _RE_TEN_PULL)[0]
            or _match_in_rows(bottom_rows, SINGLE_PULL_ROI, _RE_SINGLE_PULL)[0]
        )

    @staticmethod
    def _make_band_find_text_box(
        rt: Runtime,
        frame,
        cache: dict[str, list[tuple[tuple[int, int, int, int], str]]],
    ):
        """Return a find_text_box callback backed by lazy per-band OCR caching."""
        def _band_rows(key: str, band_roi: list[int]):
            rows = cache.get(key)
            if rows is None:
                rows = _ocr_band_rows(rt, band_roi, frame)
                cache[key] = rows
            return rows

        def _cached_find_text_box(_rt: Runtime, roi: list[int], pattern: re.Pattern[str], _frame=None):
            if roi == SKIP_ALL_ROI or roi == HEADER_ROI or roi == BLING_ROI:
                return _match_in_rows(_band_rows("top", TOP_BAND_ROI), roi, pattern)
            if roi == CONGRATS_ROI or roi == MODAL_ROI or roi == INTERACT_PROMPT_ROI:
                return _match_in_rows(_band_rows("mid", MID_BAND_ROI), roi, pattern)
            if roi in (SKIP_ROI, CONTINUE_ROI, TEN_PULL_ROI, SINGLE_PULL_ROI, DAILY_REMAIN_ROI, TEN_COST_ROI, SINGLE_COST_ROI):
                return _match_in_rows(_band_rows("bottom", BOTTOM_BAND_ROI), roi, pattern)
            return _find_text_box(_rt, roi, pattern, _frame)

        return _band_rows, _cached_find_text_box

    def _ensure_machine_ui(self, rt: Runtime) -> bool:
        """Support starting either directly inside the Gungunji UI or standing in front of it."""
        for attempt in range(5):
            if rt.stopped:
                return False
            frame = rt.capture()
            band_cache: dict[str, list[tuple[tuple[int, int, int, int], str]]] = {}
            band_rows, cached_find = self._make_band_find_text_box(rt, frame, band_cache)
            top_rows = band_rows("top", TOP_BAND_ROI)
            if _match_in_rows(top_rows, HEADER_ROI, _RE_HEADER)[0]:
                bottom_rows = band_rows("bottom", BOTTOM_BAND_ROI)
                if (
                    _match_in_rows(bottom_rows, TEN_PULL_ROI, _RE_TEN_PULL)[0]
                    or _match_in_rows(bottom_rows, SINGLE_PULL_ROI, _RE_SINGLE_PULL)[0]
                ):
                    rt.log("已在惊喜滚滚机抽取界面，直接开始抽取。")
                    rt.pause(0.45)
                    return True
            # Handle lingering reveal / settlement screen via shared handler while reusing band OCR.
            if dismiss_gungunji_reveal_step(
                rt,
                frame,
                find_text_box=cached_find,
                box_center=_box_center,
                skip_all_roi=SKIP_ALL_ROI,
                skip_all_re=_RE_SKIP_ALL,
                continue_roi=CONTINUE_ROI,
                continue_re=_RE_CONTINUE,
                congrats_roi=CONGRATS_ROI,
                congrats_re=_RE_CONGRATS,
                blank_click=SAFE_BLANK_CLICK,
                pause_seconds=0.45,
            ):
                continue
            mid_rows = band_rows("mid", MID_BAND_ROI)
            box, _ = _match_in_rows(mid_rows, INTERACT_PROMPT_ROI, _RE_INTERACT)
            if box:
                rt.log("检测到滚滚机「启动」交互提示，正在进入抽取界面。")
                rt.key("interact", 0)
                for _ in range(18):
                    if rt.stopped:
                        return False
                    rt.pause(0.35)
                    if self._is_main_screen(rt, rt.capture()):
                        # Wait briefly for pull cost labels & buttons to finish fade-in.
                        rt.pause(0.5)
                        return True
                return False
            if attempt < 4:
                rt.pause(0.35)
        return False

    def _detect_stop_condition_from_rows(
        self,
        rt: Runtime,
        mid_rows: list[tuple[tuple[int, int, int, int], str]],
    ) -> str | None:
        modal_box, modal_txt = _match_in_rows(mid_rows, MODAL_ROI, _RE_INSUFFICIENT)
        if modal_box:
            confirm_box, _ = _match_in_rows(mid_rows, MODAL_ROI, _RE_CONFIRM)
            center = _box_center(confirm_box)
            if center:
                rt.action("Click", target=[center[0], center[1]])
                rt.pause(0.3)
            return f"噗灵不足（{modal_txt}）"
        empty_box, empty_txt = _match_in_rows(mid_rows, MODAL_ROI, _RE_EMPTY_POOL)
        if empty_box:
            confirm_box, _ = _match_in_rows(mid_rows, MODAL_ROI, _RE_CONFIRM)
            center = _box_center(confirm_box)
            if center:
                rt.action("Click", target=[center[0], center[1]])
                rt.pause(0.3)
            return f"奖池已抽空（{empty_txt}）"
        return None

    def _detect_stop_condition(self, rt: Runtime, frame) -> str | None:
        mid_rows = _ocr_band_rows(rt, MID_BAND_ROI, frame)
        return self._detect_stop_condition_from_rows(rt, mid_rows)

    def _wait_and_clear_result(self, rt: Runtime, pull_mode: str) -> str:
        """Skip pull animation, dismiss all new-item/congrats screens, and return to main UI."""
        deadline = time.monotonic() + 30.0
        saw_transition = False
        while time.monotonic() < deadline and not rt.stopped:
            frame = rt.capture()

            band_cache: dict[str, list[tuple[tuple[int, int, int, int], str]]] = {}
            band_rows, cached_find = self._make_band_find_text_box(rt, frame, band_cache)

            # Pass 1 (Top band): check >>跳过全部 & main-screen header together.
            top_rows = band_rows("top", TOP_BAND_ROI)
            skip_all_box, _ = _match_in_rows(top_rows, SKIP_ALL_ROI, _RE_SKIP_ALL)
            if skip_all_box:
                saw_transition = True
                center = _box_center(skip_all_box)
                if center:
                    rt.action("Click", target=[center[0], center[1]])
                    rt.pause(0.45)
                    continue

            # Pass 2 (Mid band): check stop modals (insufficient/empty) before any reveal click.
            mid_rows = band_rows("mid", MID_BAND_ROI)
            stop_reason = self._detect_stop_condition_from_rows(rt, mid_rows)
            if stop_reason:
                return stop_reason

            # Pass 3 (Shared handler reusing cached top/mid/bottom band OCR): skip / continue / congrats.
            if dismiss_gungunji_reveal_step(
                rt,
                frame,
                find_text_box=cached_find,
                box_center=_box_center,
                skip_all_roi=SKIP_ALL_ROI,
                skip_all_re=_RE_SKIP_ALL,
                skip_roi=SKIP_ROI,
                skip_re=_RE_SKIP,
                continue_roi=CONTINUE_ROI,
                continue_re=_RE_CONTINUE,
                congrats_roi=CONGRATS_ROI,
                congrats_re=_RE_CONGRATS,
                blank_click=SAFE_BLANK_CLICK,
                pause_seconds=0.45,
            ):
                saw_transition = True
                continue

            # Returned to main Gungunji screen (already parsed from top_rows + bottom_rows).
            bottom_rows = band_rows("bottom", BOTTOM_BAND_ROI)
            if _match_in_rows(top_rows, HEADER_ROI, _RE_HEADER)[0] and (
                _match_in_rows(bottom_rows, TEN_PULL_ROI, _RE_TEN_PULL)[0]
                or _match_in_rows(bottom_rows, SINGLE_PULL_ROI, _RE_SINGLE_PULL)[0]
            ):
                if saw_transition or time.monotonic() > deadline - 25.0:
                    return "ok"

            rt.pause(0.3)
        return "timeout"

    def run(self, context, argv):
        rt = Runtime(context)
        opts = self._read_options(context)
        pull_mode = opts["pull_mode"]
        max_pulls = opts["max_pulls"]
        reserve_bling = opts["reserve_bling"]
        default_cost = opts["default_cost"]
        mode_label = "单抽" if pull_mode == "single" else "十连"
        completed = 0
        total_spent = 0

        try:
            rt.log(
                f"滚滚机自动抽取开始：{mode_label}，最多 {max_pulls} 轮，"
                f"保留噗灵下限 {reserve_bling:,}。"
            )
            if not self._ensure_machine_ui(rt):
                rt.log("未识别到滚滚机抽取界面，请先站在滚滚机前（出现「启动」提示）或打开抽取界面后再开始。")
                return False

            for round_idx in range(1, max_pulls + 1):
                if rt.stopped:
                    break
                frame = rt.capture()
                mid_rows = _ocr_band_rows(rt, MID_BAND_ROI, frame)
                stop_reason = self._detect_stop_condition_from_rows(rt, mid_rows)
                if stop_reason:
                    rt.log(f"滚滚机抽取停止：{stop_reason}（已完成 {completed} 轮{mode_label}）。")
                    break

                # Merged top + bottom band OCR replaces 5 separate per-ROI OCR calls.
                top_rows = _ocr_band_rows(rt, TOP_BAND_ROI, frame)
                bottom_rows = _ocr_band_rows(rt, BOTTOM_BAND_ROI, frame)

                daily_raw = _join_in_rows(bottom_rows, DAILY_REMAIN_ROI)
                m_daily = _RE_DAILY_REMAIN.search(daily_raw)
                daily_rem = int(m_daily.group(1)) if m_daily else None
                if daily_rem is not None:
                    need_rolls = 1 if pull_mode == "single" else 10
                    if daily_rem < need_rolls:
                        rt.log(f"今日剩余滚动次数（{daily_rem}）不足本次{mode_label}，已自动停止。")
                        break

                cost_roi = SINGLE_COST_ROI if pull_mode == "single" else TEN_COST_ROI
                cost_raw = _join_in_rows(bottom_rows, cost_roi)
                if _RE_FREE.search(cost_raw):
                    pull_cost = 0
                else:
                    parsed_cost = _parse_bling(cost_raw)
                    if parsed_cost is not None and 0 < parsed_cost <= 500_000:
                        pull_cost = parsed_cost
                    else:
                        pull_cost = self._read_pull_cost(rt, pull_mode, default_cost, frame)

                bling = _parse_bling(_join_in_rows(top_rows, BLING_ROI))
                if bling is None:
                    bling = self._read_bling(rt, frame)
                if bling is not None and pull_cost > 0:
                    if bling < pull_cost:
                        rt.log(f"当前噗灵（{bling:,}）不足本次{mode_label}（需 {pull_cost:,}），已停止。")
                        break
                    if reserve_bling > 0 and bling - pull_cost < reserve_bling:
                        rt.log(
                            f"当前噗灵（{bling:,}）扣除本次{mode_label}（{pull_cost:,}）后将低于保留下限"
                            f"（{reserve_bling:,}），已安全停止。"
                        )
                        break

                btn_roi = SINGLE_PULL_ROI if pull_mode == "single" else TEN_PULL_ROI
                btn_pat = _RE_SINGLE_PULL if pull_mode == "single" else _RE_TEN_PULL
                btn_box, _ = _match_in_rows(bottom_rows, btn_roi, btn_pat)
                if btn_box is None:
                    btn_box, _ = self._detect_pull_button(rt, pull_mode, frame)
                center = _box_center(btn_box)
                if center is None:
                    rt.log(f"第 {round_idx} 轮未找到「{'滚动一次' if pull_mode == 'single' else '滚动十次'}」按钮，已停止抽取。")
                    break

                cost_note = "免费" if pull_cost == 0 else f"消耗 {pull_cost:,}"
                rt.log(
                    f"滚滚机第 {round_idx}/{max_pulls} 轮{mode_label}（{cost_note}"
                    + (f"，当前噗灵 {bling:,}" if bling is not None else "")
                    + "）。"
                )
                rt.action("Click", target=[center[0], center[1]])
                rt.pause(0.55)

                outcome = self._wait_and_clear_result(rt, pull_mode)
                if outcome == "ok":
                    completed += 1
                    total_spent += pull_cost
                    continue
                if outcome == "timeout":
                    rt.log(f"第 {round_idx} 轮等待动画或结算超时，为避免误操作已停止。")
                    return completed > 0
                rt.log(f"滚滚机抽取停止：{outcome}（已完成 {completed} 轮{mode_label}）。")
                break

            rt.log(f"滚滚机自动抽取结束：共完成 {completed} 轮{mode_label}，预计消耗 {total_spent:,} 噗灵。")
            return True
        except TaskStopped:
            rt.log(f"滚滚机自动抽取已手动停止（已完成 {completed} 轮{mode_label}）。")
            raise
        except Exception as error:
            if not rt.stopped:
                rt.diagnostic("gungunji", str(error))
            rt.log(f"滚滚机自动抽取异常中断：{error}（已完成 {completed} 轮{mode_label}）。")
            return False
