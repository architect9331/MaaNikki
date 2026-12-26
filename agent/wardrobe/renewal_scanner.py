"""Full tall-window Clothing Glow-Up (服装焕新) scanner coordinator & compatibility facade."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
import re

import cv2
import numpy as np

from account_state import AccountState
from daily.settings import ROOT
from tall_window import tall_window
from ui_grid.pearpal_nav import PEAR_PAL_NEXT_PAGE, PEAR_PAL_PREV_PAGE, open_pear_pal_entry
from .glyph_match import clean_clothing_name
from .model import WardrobeCatalog
from .progress import wardrobe_snapshot
from .renewal_category_scanner import RenewalCategoryScanner
from .renewal_card_reader import (
    CARD_H,
    CARD_W,
    COL_PITCH,
    COLS,
    FIRST_X,
    GRID_BOTTOM_MARGIN,
    GRID_SCROLL_TARGET,
    GRID_TOP,
    MAX_LEVEL,
    REGULAR_STEP_DY,
    REJUV_SCROLL_PROFILE,
    RENEWED_LEVEL,
    ROW_PITCH_EXACT,
    batch_read_rows_ocr as _batch_read_rows_ocr,
    build_scroll_anchors as _build_scroll_anchors,
    detect_grid_cards_with_retry,
    detect_occupied_rejuv_rows as _detect_occupied_rejuv_rows,
    detect_rejuv_rows,
    encode_card_thumbnail as _encode_card_thumbnail,
    extract_card_crop as _extract_card_crop,
    has_renewed_star,
    is_card_artwork_present as _is_card_artwork_present,
    is_card_present,
    measure_rejuv_scroll_delta as _measure_rejuv_scroll_delta,
    park_point as _park_point,
    parse_rejuv_level,
    read_single_ocr as _read_single_ocr,
    retry_unmatched_card_ocr as _retry_unmatched_card_ocr,
    same_rejuv_grid as _same_rejuv_grid,
    scroll_rejuv_and_park as _scroll_rejuv_and_park,
    scroll_rejuv_to_top as _scroll_rejuv_to_top,
)
from .renewal_merger import (
    default_scoring as _default_scoring,
    merge_wardrobe_inventory,
    owned_groups_from_role,
    persist_renewal_scan,
)
from .renewal_rail_nav import (
    ACC_SUBLIST_NUDGE_DY,
    ACCESSORY_PARTS,
    RAIL_BOTTOM_MARGIN,
    RAIL_CENTER_X,
    RAIL_GLOW_X0,
    RAIL_GLOW_X1,
    RAIL_MAJOR_MAX_Y,
    RAIL_MAX_Y,
    RAIL_MINOR_BAND_HEIGHT,
    RAIL_MINOR_BAND_TOP_OFFSET,
    RAIL_MINOR_BOTTOM_MARGIN,
    RAIL_MINOR_SIZE,
    RAIL_MINOR_X0,
    RAIL_SIZE,
    RAIL_TOP_SLOT,
    RAIL_TOP_Y,
    RAIL_X0,
    RejuvenateModel,
    RenewalRailNavigator,
    load_rejuvenate_model as _load_rejuvenate_model,
    load_wardrobe_catalogs,
)
from .scanner import MAKEUP_PARTS

_load_cached_catalogs = load_wardrobe_catalogs

HEADER_ROI = [65, 15, 200, 48]
FILTER_BTN = [824, 52]
FILTER_RESET_ROI = [450, 475, 185, 65]
FILTER_CONFIRM_ROI = [645, 475, 185, 65]
FILTER_RESET = [543, 512]
FILTER_CONFIRM = [734, 512]
SORT_BOX_ROI = [848, 34, 300, 36]
SORT_MENU_ROI = [820, 72, 410, 250]
SORT_DIR_ROI = [1138, 32, 68, 58]


class RenewalScanner:
    """Scanner for 美鸭梨 -> 服装焕新, syncing both wardrobe ownership and levels (0..11)."""

    INCREMENTAL_STOP_STREAK = 12

    def __init__(self, rt, account: AccountState | None = None, *, mode: str = "full"):
        self.rt = rt
        self.account = account or AccountState.for_runtime(ROOT, rt)
        self.mode = "incremental" if mode == "incremental" else "full"
        from data_paths import data_path
        self.crafting, self.scoring = load_wardrobe_catalogs()
        self.model = _load_rejuvenate_model(str(self.scoring.get("version") or ""))
        self.rail = RenewalRailNavigator(rt, self.model)
        self.wb_catalog = WardrobeCatalog(
            data_path("resource/model/wardrobe"),
            data_path("resource/data/wardrobe_scoring.json"),
        )
        self._started_at = datetime.now(timezone.utc).isoformat()
        self.summary: dict = {
            "complete": False,
            "mode": self.mode,
            "tall_mode": False,
            "scanned_cards": 0,
            "matched_groups": 0,
            "added_items": 0,
            "updated_levels": 0,
            "unmatched_count": 0,
            "unmatched_samples": [],
            "pending_review": [],
            "parts": {},
        }
        self.scanned_levels: dict[str, int] = {}
        self.scanned_renewed: dict[str, bool] = {}
        self._confirmed_aliases: dict[str, str] = {}
        # Full mode batches periodic saves only on changed categories to avoid empty fsyncs;
        # these keep the run's running totals across saves.
        self._saved_added = 0
        self._saved_levels = 0
        self._dirty_parts_since_save = 0
        self._last_saved_scanned_len = 0
        self._last_scan_frame: np.ndarray | None = None

    def _owned_groups(self, role: dict) -> set[str]:
        return owned_groups_from_role(role, self.scoring)

    def open(self) -> bool:
        return open_pear_pal_entry(
            self.rt,
            "MaaNikki_Rejuvenate_Entrance",
            "MaaNikki_RejuvenateReady",
            ensure_menu=True,
            use_find_menu_entry=True,
        )

    def _is_list_view(self, frame: np.ndarray | None) -> bool:
        if frame is None:
            return False
        cid, _yc, _sc = self.model.detect_active_category(frame)
        if cid is not None:
            return True
        sort_text = clean_clothing_name(self.rt.text(SORT_BOX_ROI, image=frame))
        return bool(re.search(r"获得时间|品质|分数|等级|推荐|默认", sort_text))

    def ensure_list_view(self) -> bool:
        frame = self.rt.capture()
        if self._is_list_view(frame):
            return True
        if not self.rt.pause(0.35):
            return False
        frame = self.rt.capture()
        if self._is_list_view(frame):
            return True
        for _ in range(2):
            if self.rt.stopped:
                return False
            if frame is not None and self.rt.hit("MaaNikki_RejuvenateReady", image=frame):
                self.rt.key(27, delay=0.5)  # VK_ESCAPE
                frame = self.rt.capture()
                if self._is_list_view(frame):
                    self.rt.log("焕新读取：已从详情子页返回服装焕新列表。", detail=True)
                    return True
                continue
            if not self.open():
                return False
            frame = self.rt.capture()
            if self._is_list_view(frame):
                return True
        return self._is_list_view(self.rt.capture())

    def _filter_modal_open(self, frame: np.ndarray | None) -> bool:
        return frame is not None and bool(self.rt.text(FILTER_RESET_ROI, r"^重置$", image=frame))

    def _wait_filter_modal_closed(self, seconds: float = 1.5) -> bool:
        from task_control import task_time
        deadline = task_time.monotonic() + seconds
        while not self.rt.stopped:
            if not self._filter_modal_open(self.rt.capture()):
                return True
            if task_time.monotonic() >= deadline or not self.rt.pause(0.25):
                return False
        return False

    def clear_filter(self) -> None:
        if not self.rt.action("Click", target=FILTER_BTN) or not self.rt.pause(0.35):
            return
        frame = self.rt.capture()
        if not self._filter_modal_open(frame):
            if not self.rt.pause(0.25):
                return
            frame = self.rt.capture()
        if not self._filter_modal_open(frame):
            return

        if not self.rt.click_text(r"^重置$", FILTER_RESET_ROI):
            if self._filter_modal_open(self.rt.capture()):
                self.rt.action("Click", target=FILTER_RESET)
                self.rt.pause(0.25)

        if self._filter_modal_open(self.rt.capture()):
            if not self.rt.click_text(r"^(筛选|确认|确定|应用)$", FILTER_CONFIRM_ROI):
                if self._filter_modal_open(self.rt.capture()):
                    self.rt.action("Click", target=FILTER_CONFIRM)
                    self.rt.pause(0.35)
            if not self._wait_filter_modal_closed(1.5):
                self.rt.key(27, delay=0.35)  # VK_ESCAPE
        self.rt.action("TouchMove", target=_park_point(self.rt))
        self.rt.pause(0.25)

    @staticmethod
    def _sort_arrow_descending(frame: np.ndarray | None) -> tuple[bool | None, list[int]]:
        default_pt = [1172, 56]
        if frame is None:
            return None, default_pt
        x0, y0, w, h = SORT_DIR_ROI
        patch = frame[y0:y0 + h, x0:x0 + w]
        if patch.size == 0:
            return None, default_pt
        gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
        ys, xs = np.where(gray > 195)
        if len(xs) < 8:
            return None, default_pt
        ay0, ay1 = int(ys.min()), int(ys.max())
        mid_x = w // 2
        left_bright = int(np.sum(gray[:, :mid_x] > 190))
        right_bright = int(np.sum(gray[:, mid_x:] > 190))
        click_pt = [x0 + mid_x, y0 + max(10, min(h - 10, (ay0 + ay1) // 2))]
        if right_bright > left_bright + 8:
            return True, click_pt
        if left_bright > right_bright + 8:
            return False, click_pt
        return None, click_pt

    def ensure_sort_acquired_desc(self) -> None:
        frame = self.rt.capture()
        current_sort = clean_clothing_name(self.rt.text(SORT_BOX_ROI, image=frame)) if frame is not None else ""
        if "获得时间" not in current_sort:
            res = self.rt.recognize("MaaNikki_Daily_OCR", {"roi": SORT_BOX_ROI, "expected": ".+"}, image=frame)
            if res and res.hit and res.best_result is not None:
                bx, by, bw, bh = list(res.best_result.box)
                dropdown_pt = [bx + bw // 2, by + bh // 2]
            else:
                dropdown_pt = [990, 52]
            if not self.rt.action("Click", target=dropdown_pt) or not self.rt.pause(0.35):
                raise RuntimeError("未能展开服装焕新排序菜单")
            if not self.rt.click_text(r"^获得时间$", SORT_MENU_ROI):
                self.rt.action("Click", target=[950, 96])
            self.rt.pause(0.35)
            self.rt.action("TouchMove", target=_park_point(self.rt))
            self.rt.pause(0.3)
            frame = self.rt.capture()
            current_sort = clean_clothing_name(self.rt.text(SORT_BOX_ROI, image=frame)) if frame is not None else ""
            if "获得时间" not in current_sort:
                raise RuntimeError("未能将服装焕新切换为按“获得时间”排序")

        is_desc, dir_pt = self._sort_arrow_descending(frame)
        if is_desc is False:
            if not self.rt.action("Click", target=dir_pt) or not self.rt.pause(0.35):
                raise RuntimeError("未能切换服装焕新排序方向")
            self.rt.action("TouchMove", target=_park_point(self.rt))
            self.rt.pause(0.25)
            is_desc_after, _ = self._sort_arrow_descending(self.rt.capture())
            if is_desc_after is False:
                raise RuntimeError("未能确认服装焕新为“获得时间降序”")

    def _reset_rail_top(self):
        return self.rail.reset_rail_top()

    def _step_rail_down(self, prev_frame, prev_cid, prev_yc):
        return self.rail.step_rail_down(prev_frame, prev_cid, prev_yc, same_grid_fn=_same_rejuv_grid)

    def _category_expects_items(self, cid: str, owned_groups: set[str]) -> bool:
        for grp in owned_groups:
            meta = self.model.group_meta.get(grp)
            if not meta:
                continue
            part = meta.get("part")
            if (cid == "acc" and part in ACCESSORY_PARTS) or part == cid:
                return True
        return False

    def _detect_grid_cards_with_retry(self, frame, *, prev_grid_frame=None, max_wait_seconds=1.5, poll_interval=0.15):
        return detect_grid_cards_with_retry(
            self.rt,
            frame,
            prev_grid_frame=prev_grid_frame,
            max_wait_seconds=max_wait_seconds,
            poll_interval=poll_interval,
        )

    def _scan_category(
        self,
        cid: str,
        is_tall: bool,
        owned_groups: set[str],
        prev_levels: dict[str, int] | None = None,
        *,
        incremental: bool = False,
        initial_frame: np.ndarray | None = None,
        prev_grid_frame: np.ndarray | None = None,
        assume_at_top: bool = False,
        verify_sort: bool = False,
    ) -> bool:
        def _set_last_frame(f: np.ndarray) -> None:
            self._last_scan_frame = f

        cat_scanner = RenewalCategoryScanner(
            rt=self.rt,
            model=self.model,
            summary=self.summary,
            scanned_levels=self.scanned_levels,
            scanned_renewed=self.scanned_renewed,
            confirmed_aliases=self._confirmed_aliases,
            incremental_stop_streak=self.INCREMENTAL_STOP_STREAK,
            sort_box_roi=SORT_BOX_ROI,
            ensure_sort_fn=self.ensure_sort_acquired_desc,
            on_frame=_set_last_frame,
        )
        return cat_scanner.scan(
            cid,
            is_tall,
            owned_groups,
            prev_levels,
            expects_items=self._category_expects_items(cid, owned_groups),
            incremental=incremental,
            initial_frame=initial_frame,
            prev_grid_frame=prev_grid_frame,
            assume_at_top=assume_at_top,
            verify_sort=verify_sort,
        )

    def _merge_wardrobe_inventory(self, data: dict, now: str) -> tuple[int, bool]:
        return merge_wardrobe_inventory(
            data=data,
            now=now,
            mode=self.mode,
            started_at=self._started_at,
            account_uid=self.account.uid,
            scoring=self.scoring,
            model=self.model,
            wb_catalog=self.wb_catalog,
            scanned_renewed=self.scanned_renewed,
            summary_parts=self.summary.get("parts") or {},
            summary_complete=bool(self.summary.get("complete")),
        )

    def save(self, reason: str | None = None) -> None:
        if reason is not None:
            self.summary["reason"] = reason
        if not self.scanned_levels and not self.summary["parts"] and not self.summary.get("complete"):
            return
        self._saved_added, self._saved_levels = persist_renewal_scan(
            account=self.account,
            mode=self.mode,
            started_at=self._started_at,
            scoring_catalog=self.scoring,
            model=self.model,
            wb_catalog=self.wb_catalog,
            scanned_levels=self.scanned_levels,
            scanned_renewed=self.scanned_renewed,
            summary=self.summary,
            saved_added=self._saved_added,
            saved_levels=self._saved_levels,
        )
        self._dirty_parts_since_save = 0
        self._last_saved_scanned_len = len(self.scanned_levels)

    def _missing_categories(self, visited_cids: set[str]) -> list[str]:
        return [
            self.model.category_name(cid)
            for cid in self.model.expected_categories
            if cid not in visited_cids
        ]

    def _incomplete_parts(self) -> list[str]:
        return [
            str(p.get("name") or cid)
            for cid, p in self.summary["parts"].items()
            if isinstance(p, dict) and not p.get("complete")
        ]

    @staticmethod
    def _build_incomplete_reasons(
        missing_majors: list[str],
        incomplete_parts: list[str],
        *,
        zero_cards: bool = False,
    ) -> list[str]:
        reasons = []
        if missing_majors:
            reasons.append("未读完部位：" + "、".join(missing_majors))
        if incomplete_parts:
            reasons.append("未到底部部位：" + "、".join(incomplete_parts))
        if zero_cards:
            reasons.append("未读取到任何服装卡片")
        return reasons

    def _record_incomplete_diagnostic(
        self,
        stage: str,
        is_tall: bool,
        visited_cids: set[str],
        last_frame: np.ndarray | None,
        last_cid: str | None,
        last_yc: int | None,
        step_trace: list[dict],
    ) -> None:
        missing_majors = self._missing_categories(visited_cids)
        incomplete_parts = self._incomplete_parts()
        zero_cards = self.summary.get("scanned_cards", 0) == 0
        reasons = self._build_incomplete_reasons(missing_majors, incomplete_parts, zero_cards=zero_cards)
        diag_frame = self.rt.capture()
        if diag_frame is None:
            diag_frame = last_frame
        self.rt.diagnostic(
            stage,
            "；".join(reasons) or "焕新读取未完成",
            image=diag_frame,
            details={
                "mode": self.mode,
                "tall_mode": bool(is_tall),
                "scanned_cards": self.summary.get("scanned_cards", 0),
                "frame_shape": list(diag_frame.shape[:2]) if diag_frame is not None else None,
                "visited_cids": sorted(visited_cids),
                "missing_majors": missing_majors,
                "incomplete_parts": incomplete_parts,
                "last_cid": last_cid,
                "last_yc": last_yc,
                "rail_debug": self.model.debug_active_category(diag_frame) if diag_frame is not None else None,
                "step_trace": step_trace[-16:],
            },
        )

    def _walk_rail_once(
        self,
        is_tall: bool,
        visited_cids: set[str],
        owned_groups: set[str],
        prev_levels: dict[str, int],
        step_trace: list[dict],
    ) -> tuple[np.ndarray | None, str | None, int | None]:
        frame, cid, yc = self._reset_rail_top()
        prev_cid: str | None = None
        prev_grid_frame: np.ndarray | None = None
        sort_verified = False
        acc_expand_retries = 0
        in_accessory_sublist = False

        def _trace(step: int, cur_cid, cur_yc, moved: bool) -> None:
            step_trace.append({
                "step": step,
                "cid": cur_cid,
                "yc": cur_yc,
                "moved": moved,
                "parts_count": len(self.summary["parts"]),
            })

        for step in range(56):
            if self.rt.stopped or frame is None:
                break
            if cid == "299":
                visited_cids.add("299")
                prev_cid, in_accessory_sublist, prev_grid_frame = "299", False, frame
                frame, cid, yc, moved = self._step_rail_down(frame, cid, yc)
                _trace(step, cid, yc, moved)
                if not moved:
                    break
                continue
            if cid == "acc":
                frame, cid, yc, acc_expand_retries, handled = self.rail.resolve_accessory_header(
                    frame, yc,
                    in_accessory_sublist=in_accessory_sublist,
                    acc_expand_retries=acc_expand_retries,
                )
                if handled:
                    _trace(step, cid, yc, cid not in (None, "acc"))
                    continue
                prev_grid_frame = frame
                frame, cid, yc, moved = self._step_rail_down(frame, cid, yc)
                _trace(step, cid, yc, moved)
                if not moved:
                    break
                continue
            if cid is None or cid in visited_cids:
                if cid in ACCESSORY_PARTS:
                    in_accessory_sublist, acc_expand_retries = True, 0
                if cid in visited_cids and (not self._missing_categories(visited_cids) or cid == "299"):
                    break
                prev_grid_frame = frame
                frame, cid, yc, moved = self._step_rail_down(frame, cid, yc)
                _trace(step, cid, yc, moved)
                if not moved:
                    break
                continue

            visited_cids.add(cid)
            if cid in ACCESSORY_PARTS:
                in_accessory_sublist, acc_expand_retries = True, 0
            else:
                in_accessory_sublist = False
            fresh_switch = prev_cid is not None and cid != prev_cid
            self._last_scan_frame = frame
            self.rt.log(f"焕新读取：正在读取「{self.model.category_name(cid)}」。", detail=True)
            self._scan_category(
                cid, is_tall, owned_groups, prev_levels,
                incremental=(self.mode == "incremental"),
                initial_frame=frame,
                prev_grid_frame=prev_grid_frame if fresh_switch else None,
                assume_at_top=(self.mode == "incremental" and fresh_switch),
                verify_sort=(self.mode == "incremental" and not sort_verified),
            )
            sort_verified, prev_cid = True, cid
            if self.mode != "incremental":
                # Avoid empty fsyncs on 0-card/unchanged categories; batch periodic checkpoints
                # every 4 categories with newly observed data (final/finally save flushes all).
                part_info = self.summary["parts"].get(cid) or {}
                part_has_change = (
                    int(part_info.get("cards") or 0) > 0
                    and (
                        len(self.scanned_levels) > self._last_saved_scanned_len
                        or any(
                            prev_levels.get(grp) != lv
                            for grp, lv in self.scanned_levels.items()
                            if (self.model.group_meta.get(grp) or {}).get("part") == cid
                        )
                    )
                )
                if part_has_change:
                    self._dirty_parts_since_save += 1
                    if self._dirty_parts_since_save >= 4:
                        self.save()
            if not self._missing_categories(visited_cids):
                _trace(step, cid, yc, False)
                break

            if self.mode == "incremental":
                nav_frame = self._last_scan_frame if self._last_scan_frame is not None else frame
                prev_grid_frame = nav_frame
                frame, cid, yc, moved = self._step_rail_down(nav_frame, cid, yc)
            else:
                frame = self.rt.capture()
                prev_grid_frame = frame
                cid_now, yc_now, _sc = self.model.detect_active_category(frame)
                cid_use = cid_now if (cid_now is not None and cid_now != "acc") else cid
                yc_use = yc_now if (cid_now is not None and cid_now != "acc" and yc_now is not None) else yc
                frame, cid, yc, moved = self._step_rail_down(frame, cid_use, yc_use)
            _trace(step, cid, yc, moved)
            if not moved or (cid in visited_cids and cid == "299"):
                break
        return frame, cid, yc

    def _scan_rail(
        self,
        is_tall: bool,
        visited_cids: set[str],
        owned_groups: set[str],
        prev_levels: dict[str, int],
        step_trace: list[dict],
    ) -> tuple[np.ndarray | None, str | None, int | None]:
        frame, cid, yc = self._walk_rail_once(is_tall, visited_cids, owned_groups, prev_levels, step_trace)
        missed = self._missing_categories(visited_cids)
        if self.mode == "full" and not self.rt.stopped and missed and bool(visited_cids - {"299"}):
            self.rt.log(
                f"焕新读取：检测到遗漏部位（{'、'.join(missed[:6])}{'等' if len(missed) > 6 else ''}），回到顶部补扫一次。",
                detail=True,
            )
            frame, cid, yc = self._walk_rail_once(is_tall, visited_cids, owned_groups, prev_levels, step_trace)
        return frame, cid, yc

    def _prepare_run_state(self) -> tuple[set[str], dict[str, int]]:
        role = self.account.load()
        raw_aliases = (role.get("wardrobe") or {}).get("renewal_confirmed_aliases")
        self._confirmed_aliases = (
            {str(k): str(v) for k, v in raw_aliases.items() if k and v}
            if isinstance(raw_aliases, dict)
            else {}
        )
        owned_groups = self._owned_groups(role)
        prev_levels = {
            str(k): int(v)
            for k, v in (((role.get("wardrobe") or {}).get("scoring") or {}).get("levels") or {}).items()
            if isinstance(v, int)
        }
        prev_renewal = (role.get("wardrobe") or {}).get("renewal_scan") or {}
        prev_parts = prev_renewal.get("parts") if isinstance(prev_renewal.get("parts"), dict) else {}
        missing_accessory_baseline = not all(p in prev_parts for p in self.model.minor_ids)
        if self.mode == "incremental" and (
            not owned_groups
            or not wardrobe_snapshot(role).get("complete")
            or missing_accessory_baseline
        ):
            self.mode = "full"
            self.summary["mode"] = "full"
            if missing_accessory_baseline and owned_groups and wardrobe_snapshot(role).get("complete"):
                self.rt.log("焕新读取：检测到此前饰品子分类尚未完整读取，自动切换为完整读取以补全全部饰品。")
            else:
                self.rt.log("焕新读取：当前尚无完整衣柜基准，自动切换为首次完整读取。")
        return owned_groups, prev_levels

    def _record_history(self) -> None:
        from collection.material_calc import record_material_history
        record_material_history(self.account, self.crafting, self.scoring)

    def run(self) -> bool:
        if not self.open():
            raise RuntimeError("未能打开服装焕新页面")
        if not self.ensure_list_view():
            raise RuntimeError("未能确认服装焕新列表页面")
        owned_groups, prev_levels = self._prepare_run_state()

        self.clear_filter()
        if not self.ensure_list_view():
            raise RuntimeError("清空筛选后未能保持在服装焕新列表页面")
        if self.mode == "incremental":
            self.ensure_sort_acquired_desc()

        visited_cids: set[str] = set()
        saved_final = False
        need_regular_fallback = False
        try:
            tall_ctx = tall_window(self.rt) if self.mode == "full" else nullcontext(False)
            with tall_ctx as is_tall:
                self.summary["tall_mode"] = bool(is_tall)
                if is_tall:
                    self.rt.log("焕新读取：已切换超长竖屏模式，正在读取各部位服装等级与焕新状态。")
                elif self.mode == "incremental":
                    self.rt.log("焕新读取：正在常规窗口按获得时间快速增量同步。", detail=True)

                tall_trace: list[dict] = []
                last_frame, last_cid, last_yc = self._scan_rail(
                    bool(is_tall), visited_cids, owned_groups, prev_levels, tall_trace,
                )
                need_regular_fallback = bool(is_tall and not self.summary["parts"] and not self.rt.stopped)
                if not self.rt.stopped and (
                    self._missing_categories(visited_cids)
                    or self._incomplete_parts()
                    or self.summary.get("scanned_cards", 0) == 0
                ):
                    self._record_incomplete_diagnostic(
                        "renewal_tall_fallback" if need_regular_fallback else "renewal_incomplete",
                        bool(is_tall), visited_cids, last_frame, last_cid, last_yc, tall_trace,
                    )

            if need_regular_fallback:
                self.rt.log("焕新读取：超长竖屏模式未能识别左侧部位栏，自动切回常规窗口继续读取。")
                visited_cids.clear()
                self.summary["tall_mode"] = False
                fallback_trace: list[dict] = []
                last_frame, last_cid, last_yc = self._scan_rail(
                    False, visited_cids, owned_groups, prev_levels, fallback_trace,
                )
                if not self.rt.stopped and (
                    self._missing_categories(visited_cids)
                    or self._incomplete_parts()
                    or self.summary.get("scanned_cards", 0) == 0
                ):
                    self._record_incomplete_diagnostic(
                        "renewal_incomplete",
                        False, visited_cids, last_frame, last_cid, last_yc, fallback_trace,
                    )

            missing_majors = self._missing_categories(visited_cids)
            incomplete_parts = self._incomplete_parts()
            zero_cards = self.summary.get("scanned_cards", 0) == 0
            parts_complete = bool(self.summary["parts"]) and not incomplete_parts
            self.summary["complete"] = bool(not missing_majors and parts_complete and not zero_cards)
            reasons = self._build_incomplete_reasons(missing_majors, incomplete_parts, zero_cards=zero_cards)
            self.save("；".join(reasons) if reasons else None)
            saved_final = True
            self._record_history()
            return self.summary["complete"]
        finally:
            if not saved_final and (self.scanned_levels or self.summary["parts"]):
                try:
                    missing_now = self._missing_categories(visited_cids)
                    self.save("未读完部位：" + "、".join(missing_now) if missing_now else "读取中断")
                except Exception:
                    pass
            if not self.rt.stopped:
                self.rt.main()
