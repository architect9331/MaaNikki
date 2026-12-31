"""Unified reward-overlay dismissal, modal OCR detectors, and blocking-modal handlers."""
from __future__ import annotations

import re

import cv2
from navigation.models import NavigationError
from task_control import task_time as time

REWARD_BLANK_CLICK_TARGET = [640, 660]
REWARD_TARGET_PAGES = frozenset({
    "MaaNikki_RewardLayer",
    "MaaNikki_RewardLayerPrompt",
    "MaaNikki_RewardOverlayReady",
    "MaaNikki_RewardOverlayContinue",
    "MaaNikki_Dig_SkipReward",
    "MaaNikki_Energy_SkipReward",
    "MaaNikki_Monthly_ParadiseReward",
    "MaaNikki_Monthly_ParadiseContinue",
    "MaaNikki_Crown_SummitArrivalReady",
    "MaaNikki_Crown_EntryRewardReady",
    "MaaNikki_Crown_EntryRewardTitle",
    "MaaNikki_Pursuit_UpgradeResult",
})

EXPIRED_NOTICE_ROI = [420, 175, 440, 385]
_RE_NOTICE_TITLE = re.compile(r"^提示$")
_RE_EXPIRED_NOTICE_BODY = re.compile(
    r"以下道具已[过過]期|道具已[过過]期或即[将將][过過]期|已[过過]期或即[将將][过過]期"
)
_RE_NOTICE_CONFIRM = re.compile(r"^确认$|^確認$")
_RE_NOTICE_CANCEL = re.compile(r"^取消$")
BLESSING_DECOMPOSE_TUTORIAL_ROI = [670, 190, 320, 130]
BLESSING_DECOMPOSE_TUTORIAL_TARGET = [1040, 245]
_RE_DECOMPOSE_TUTORIAL = re.compile(r"分解后预计获得|闪光粒子数量|将在此显示")
BLESSING_DECOMPOSE_TUTORIAL_STEP2_ROI = [785, 610, 300, 95]
BLESSING_DECOMPOSE_TUTORIAL_STEP2_TARGET = [1155, 658]
_RE_DECOMPOSE_TUTORIAL_STEP2 = re.compile(
    r"点击可将选中的祝福闪光分解|祝福闪光分解并转换|转换为闪光粒子"
)
SAFE_AREA_MODAL_ROI = [360, 200, 560, 320]
_RE_SAFE_AREA_BODY = re.compile(r"是否返回安全[区區]域")
FISHING_QUIT_MODAL_ROI = [360, 195, 560, 315]
_RE_FISHING_QUIT_TITLE = re.compile(r"退出[钓釣][鱼魚]|退出[钓釣][陨隕]星")
_RE_FISHING_QUIT_BODY = re.compile(r"确定退出当前[钓釣].*模式|当前[钓釣].*[进進]度[将將]中断")
DISCONNECT_NOTICE_ROI = [360, 220, 560, 300]
_RE_DISCONNECT_NOTICE_BODY = re.compile(r"返回登[录錄]界面|尝试重新进入游[戏戲]")
_RE_UPDATE_RESTART_BODY = re.compile(r"更新完成.*(?:请|請)重[启啟啓]|(?:请|請)重[启啟啓]游[戏戲]")
_RE_NETWORK_NOTICE_BODY = re.compile(
    r"网[络絡]状况不佳|网[络絡](连接)?异常|请稍后再试|网[关關][链鏈连連]接断开|(?:请|請)[检檢]查网[络絡]"
)
NETWORK_NOTICE_CHECK_INTERVAL = 1.0
BLESSING_OVERFLOW_MODAL_ROI = [360, 195, 560, 315]
_RE_BLESSING_OVERFLOW_TITLE = re.compile(r"祝福[闪閃]光[数數]量溢出")
_RE_BLESSING_OVERFLOW_BODY = re.compile(r"祝福[闪閃]光[数數]量已超[过過]容量上限")
MISSING_RESOURCE_MODAL_ROI = [340, 150, 600, 420]
CENTER_MODAL_OCR_ROI = MISSING_RESOURCE_MODAL_ROI
MISSING_RESOURCE_CLOSE_TARGET = [906, 183]
_RE_MISSING_RESOURCE_TITLE = re.compile(r"缺失[资資]源")
_RE_MISSING_RESOURCE_BODY = re.compile(
    r"[检檢][测測]到缺少[「“\"]([^」”\"]+)[」”\"][资資]源|[检檢][测測]到缺少.*[资資]源"
)
_RE_MISSING_RESOURCE_ACTION = re.compile(r"^前往[设設]置$|^下[载載]$")


def step_dismiss_reward_input(
    rt,
    attempt: int,
    *,
    pause_seconds: float = 0.25,
    click_target=None,
    blank_click_after: int = 2,
) -> bool:
    """Submit one skip-key or alternating blank-area click to dismiss a reward overlay.

    Prefer the configured skip/interact key first so background keyboard dismissal
    stays cursor-free; once ``attempt >= blank_click_after``, alternate odd attempts
    with a safe blank-area click matching the "[key] / 左键 空白区域继续" prompt.
    """
    use_blank_click = attempt >= blank_click_after and attempt % 2 == 1
    if use_blank_click:
        target = list(REWARD_BLANK_CLICK_TARGET if click_target is None else click_target)
        ok = bool(rt.action("Click", target=target))
        if ok and pause_seconds > 0:
            return bool(rt.pause(pause_seconds))
        return ok
    return bool(rt.key("skip", pause_seconds))


def dismiss_click_modal(
    rt,
    *,
    detect,
    click,
    initial_target=None,
    max_attempts: int = 3,
    clear_frames: int = 2,
    check_timeout: float = 2.5,
    pause_seconds: float = 0.25,
) -> bool | None:
    """Click a detected blocking modal button and wait for consecutive clear frames."""
    target = initial_target if initial_target is not None else detect()
    if target is None:
        return None
    for attempt in range(max_attempts):
        if rt.stopped:
            return False
        if attempt > 0:
            with rt.observe(fresh=True):
                target = detect()
            if target is None:
                return True
        if not click(target):
            return False
        clear = 0
        check_deadline = time.monotonic() + check_timeout
        while not rt.stopped and time.monotonic() < check_deadline:
            with rt.observe(fresh=True):
                if rt.hit("MaaNikki_MainDetected"):
                    return True
                still_open = detect() is not None
            if still_open:
                clear = 0
            else:
                clear += 1
                if clear >= clear_frames:
                    return True
            if not rt.pause(pause_seconds):
                return False
    return False


def dismiss_gungunji_reveal_step(
    rt,
    frame,
    *,
    find_text_box,
    box_center,
    skip_all_roi,
    skip_all_re,
    continue_roi,
    continue_re,
    congrats_roi,
    congrats_re,
    skip_roi=None,
    skip_re=None,
    blank_click=REWARD_BLANK_CLICK_TARGET,
    pause_seconds: float = 0.45,
) -> str | None:
    """Handle one reveal/congrats/skip prompt step on the Gungunji pull screen.

    Returns ``'skip_all'``, ``'skip'``, ``'continue'`` when handled, or ``None``.
    """
    skip_all_box, _ = find_text_box(rt, skip_all_roi, skip_all_re, frame)
    if skip_all_box:
        center = box_center(skip_all_box)
        if center:
            rt.action("Click", target=[center[0], center[1]])
            rt.pause(pause_seconds)
            return "skip_all"
    if skip_roi is not None and skip_re is not None:
        skip_box, _ = find_text_box(rt, skip_roi, skip_re, frame)
        if skip_box:
            rt.key("interact", 0)
            rt.pause(pause_seconds)
            return "skip"
    cont_box, _ = find_text_box(rt, continue_roi, continue_re, frame)
    congrats_box, _ = find_text_box(rt, congrats_roi, congrats_re, frame)
    if cont_box or congrats_box:
        rt.action("Click", target=[blank_click[0], blank_click[1]])
        rt.pause(pause_seconds)
        return "continue"
    return None


def _iter_modal_rows(rows, *, min_score: float = 0.4):
    """Yield ``(clean_text, box, cx, cy)`` for valid OCR rows."""
    for row in rows or ():
        if row is None:
            continue
        clean = str(getattr(row, "text", "") or "").strip()
        if not clean:
            continue
        score = getattr(row, "score", 1.0)
        if isinstance(score, (int, float)) and score < min_score:
            continue
        box = getattr(row, "box", None)
        if not box or len(box) < 4:
            continue
        bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
        yield clean, [bx, by, bw, bh], bx + bw * 0.5, by + bh * 0.5


def find_expired_notice_confirm_box(rows):
    """Locate the centered Confirm button on the item-expiry notice modal."""
    has_title = False
    has_body = False
    has_cancel = False
    confirm_box = None
    for clean, box, cx, cy in _iter_modal_rows(rows):
        if 170 <= cy <= 300 and 440 <= cx <= 840 and _RE_NOTICE_TITLE.search(clean):
            has_title = True
        if 235 <= cy <= 355 and 420 <= cx <= 860 and _RE_EXPIRED_NOTICE_BODY.search(clean):
            has_body = True
        if 415 <= cy <= 560:
            if 380 <= cx <= 900 and _RE_NOTICE_CANCEL.search(clean):
                has_cancel = True
            if 525 <= cx <= 755 and confirm_box is None and _RE_NOTICE_CONFIRM.search(clean):
                confirm_box = box
    if has_title and has_body and confirm_box is not None and not has_cancel:
        return confirm_box
    return None


def find_blessing_decompose_tutorial_target(rows):
    """Locate the spotlight cutout click target on the first-time decompose tutorial."""
    parts = []
    for row in rows or ():
        if row is None:
            continue
        clean = str(getattr(row, "text", "") or "").strip()
        if not clean:
            continue
        score = getattr(row, "score", 1.0)
        if isinstance(score, (int, float)) and score < 0.45:
            continue
        parts.append(clean)
    joined = "".join(parts)
    if joined and _RE_DECOMPOSE_TUTORIAL.search(joined):
        return list(BLESSING_DECOMPOSE_TUTORIAL_TARGET)
    if joined and _RE_DECOMPOSE_TUTORIAL_STEP2.search(joined):
        return list(BLESSING_DECOMPOSE_TUTORIAL_STEP2_TARGET)
    return None


def find_safe_area_confirm_box(rows):
    """Locate the right-hand Confirm button on the safe-area return modal."""
    has_body = False
    has_cancel = False
    confirm_box = None
    for clean, box, cx, cy in _iter_modal_rows(rows):
        if 240 <= cy <= 395 and 400 <= cx <= 880 and _RE_SAFE_AREA_BODY.search(clean):
            has_body = True
        if 415 <= cy <= 505:
            if 440 <= cx <= 640 and _RE_NOTICE_CANCEL.search(clean):
                has_cancel = True
            if 640 <= cx <= 840 and confirm_box is None and _RE_NOTICE_CONFIRM.search(clean):
                confirm_box = box
    if has_body and has_cancel and confirm_box is not None:
        return confirm_box
    return None


def find_fishing_quit_confirm_box(rows):
    """Locate the right-hand Confirm button on the '退出钓鱼' confirmation modal."""
    has_prompt = False
    has_cancel = False
    confirm_box = None
    for clean, box, cx, cy in _iter_modal_rows(rows):
        if 185 <= cy <= 275 and 440 <= cx <= 840 and _RE_FISHING_QUIT_TITLE.search(clean):
            has_prompt = True
        if 240 <= cy <= 395 and 380 <= cx <= 900 and _RE_FISHING_QUIT_BODY.search(clean):
            has_prompt = True
        if 415 <= cy <= 505:
            if 440 <= cx <= 640 and _RE_NOTICE_CANCEL.search(clean):
                has_cancel = True
            if 640 <= cx <= 840 and confirm_box is None and _RE_NOTICE_CONFIRM.search(clean):
                confirm_box = box
    if has_prompt and has_cancel and confirm_box is not None:
        return confirm_box
    return None


def _find_disconnect_notice_detail(rows):
    """Locate the centered Confirm button on a disconnect, relogin, or hotfix-restart modal."""
    kind = None
    has_cancel = False
    confirm_box = None
    for clean, box, cx, cy in _iter_modal_rows(rows):
        if 240 <= cy <= 410 and 380 <= cx <= 900:
            if _RE_DISCONNECT_NOTICE_BODY.search(clean):
                kind = "disconnect"
            elif kind is None and _RE_UPDATE_RESTART_BODY.search(clean):
                kind = "update_restart"
        if 415 <= cy <= 510:
            if 380 <= cx <= 900 and _RE_NOTICE_CANCEL.search(clean):
                has_cancel = True
            if 525 <= cx <= 755 and confirm_box is None and _RE_NOTICE_CONFIRM.search(clean):
                confirm_box = box
    if kind is not None and confirm_box is not None and not has_cancel:
        return confirm_box, kind
    return None, None


def find_disconnect_notice_confirm_box(rows):
    """Locate the centered Confirm button on a disconnect, relogin, or hotfix-restart modal."""
    box, _ = _find_disconnect_notice_detail(rows)
    return box


def find_network_notice_confirm_box(rows):
    """Locate the centered single 确认 of the 「网络状况不佳，请稍后再试」 notice."""
    has_body = False
    has_cancel = False
    confirm_box = None
    for clean, box, cx, cy in _iter_modal_rows(rows):
        if 240 <= cy <= 410 and 380 <= cx <= 900 and _RE_NETWORK_NOTICE_BODY.search(clean):
            has_body = True
        if 415 <= cy <= 510:
            if 380 <= cx <= 900 and _RE_NOTICE_CANCEL.search(clean):
                has_cancel = True
            if 525 <= cx <= 755 and confirm_box is None and _RE_NOTICE_CONFIRM.search(clean):
                confirm_box = box
    if has_body and confirm_box is not None and not has_cancel:
        return confirm_box
    return None


def find_blessing_overflow_cancel_box(rows):
    """Locate the left-hand Cancel button on the Eureka overflow warning modal."""
    has_overflow = False
    has_confirm = False
    cancel_box = None
    for clean, box, cx, cy in _iter_modal_rows(rows):
        if 195 <= cy <= 275 and 440 <= cx <= 840 and _RE_BLESSING_OVERFLOW_TITLE.search(clean):
            has_overflow = True
        if 265 <= cy <= 395 and 380 <= cx <= 900 and _RE_BLESSING_OVERFLOW_BODY.search(clean):
            has_overflow = True
        if 415 <= cy <= 505:
            if 440 <= cx <= 640 and cancel_box is None and _RE_NOTICE_CANCEL.search(clean):
                cancel_box = box
            if 640 <= cx <= 840 and _RE_NOTICE_CONFIRM.search(clean):
                has_confirm = True
    if has_overflow and has_confirm and cancel_box is not None:
        return cancel_box
    return None


def find_missing_resource_modal(rows):
    """Detect the v3.0 missing region resource-pack modal ("缺失资源")."""
    has_title = False
    has_body = False
    has_action = False
    region = ""
    for clean, _, cx, cy in _iter_modal_rows(rows):
        if 150 <= cy <= 230 and 500 <= cx <= 780 and _RE_MISSING_RESOURCE_TITLE.search(clean):
            has_title = True
        if 210 <= cy <= 330 and 360 <= cx <= 920:
            match = _RE_MISSING_RESOURCE_BODY.search(clean)
            if match:
                has_body = True
                if match.lastindex and match.group(1):
                    region = match.group(1).strip()
        if 450 <= cy <= 545 and 400 <= cx <= 880 and _RE_MISSING_RESOURCE_ACTION.search(clean):
            has_action = True
    if has_title and has_body and has_action:
        return {"region": region, "close_target": list(MISSING_RESOURCE_CLOSE_TARGET)}
    return None


class NetworkNoticeWatch:
    """Close the 「网络状况不佳」 notice from wait loops that poll their own frames."""

    def __init__(self, rt, *, first_check=NETWORK_NOTICE_CHECK_INTERVAL, rewards=False):
        self.rt = rt
        self.rewards = rewards
        self.next_check = time.monotonic() + first_check
        self.last_clear = None

    def dismiss(self, frame):
        """Return the seconds spent closing the notice, or 0 when it is not on this frame.

        With ``rewards``, also close drops that arrive late and pop up over the current page.
        """
        started = time.monotonic()
        if frame is None or started < self.next_check:
            return 0.0
        box = self.rt.ui.network_notice_box(frame=frame)
        if box is None:
            if self.rewards and self.rt.ui.dismiss_reward() is True:
                self.rt.log("已关闭迟到的「恭喜获得」，继续当前步骤。", detail=True)
                self.next_check = time.monotonic() + NETWORK_NOTICE_CHECK_INTERVAL
                return max(0.001, time.monotonic() - started)
            self.last_clear = started
            self.next_check = time.monotonic() + NETWORK_NOTICE_CHECK_INTERVAL
            return 0.0
        if not self.rt.ui.dismiss_network_notice(box=box) and not self.rt.stopped:
            raise NavigationError("「网络状况不佳」提示未能关闭，已停止。")
        self.next_check = time.monotonic() + NETWORK_NOTICE_CHECK_INTERVAL
        return max(0.001, time.monotonic() - started)

    def loaded(self, started_at, minimum):
        """Whether the HUD had been hidden for ``minimum`` seconds before the notice appeared.

        The notice hides the HUD too, so that time must not count as a loading screen.
        """
        return started_at is not None and self.last_clear is not None and self.last_clear - started_at >= minimum


class ModalHandlersMixin:
    """Unified reward overlay, notice, overflow, tutorial, safe-area, and revive handlers."""

    REWARD_TARGET_PAGES = REWARD_TARGET_PAGES

    def reward_overlay_visible(self, *, include_title=False, allow_upgrade_result=False):
        with self.rt.observe():
            if self.rt.hit("MaaNikki_MainDetected"):
                return False
            matched = (
                self.page_matches("MaaNikki_RewardOverlayReady")
                or bool(include_title and self.rt.hit("MaaNikki_Monthly_ParadiseReward"))
                or bool(allow_upgrade_result and self.rt.hit("MaaNikki_Pursuit_UpgradeResult"))
            )
            if not matched:
                return False
            if allow_upgrade_result:
                return True
            return not self.rt.hit("MaaNikki_Pursuit_UpgradeResultStats")

    def dismiss_reward(self, *, include_title=False, allow_upgrade_result=False):
        """Close one or more queued reward popups covering the active UI page."""
        if self._dismissing_reward or not self.reward_overlay_visible(
            include_title=include_title,
            allow_upgrade_result=allow_upgrade_result,
        ):
            return None
        self._dismissing_reward = True
        deadline = time.monotonic() + 15
        try:
            for attempt in range(20):
                if self.rt.stopped or time.monotonic() >= deadline:
                    return False
                if not step_dismiss_reward_input(self.rt, attempt, pause_seconds=0.25):
                    return False
                clear = 0
                check_deadline = min(deadline, time.monotonic() + 2.5)
                while not self.rt.stopped and time.monotonic() < check_deadline:
                    with self.rt.observe(fresh=True):
                        visible = self.reward_overlay_visible(
                            include_title=True,
                            allow_upgrade_result=allow_upgrade_result,
                        )
                    if visible:
                        break
                    clear += 1
                    if clear >= 2:
                        return True
                    if not self.rt.pause(0.25):
                        return False
            return False
        finally:
            self._dismissing_reward = False

    def skip_reward(self, *, node="MaaNikki_RewardLayer", abort=None):
        deadline = time.monotonic() + 10
        while not self.rt.stopped and time.monotonic() < deadline:
            if self.rt.hit(node):
                if not self.rt.pause(1):
                    return False
                if node == "MaaNikki_RewardLayer":
                    return self.dismiss_reward(include_title=True) is True
                for attempt in range(6):
                    if not step_dismiss_reward_input(self.rt, attempt, pause_seconds=0):
                        return False
                    if self.wait_page(lambda: not self.rt.hit(node), seconds=2.5, allow_reward=True):
                        return True
                    with self.rt.observe(fresh=True):
                        if self.rt.stopped or not self.rt.hit(node):
                            return False
                return False
            if abort is not None and abort():
                return False
            if not self.rt.pause(0.3):
                break
        return False

    def dismiss_realm_confirm(self, cancel="MaaNikki_Bless_Cancel"):
        """Close a realm challenge confirmation dialog before leaving the page."""
        if not self.page_matches(cancel):
            return None
        for _ in range(3):
            if not self.rt.click_template(cancel, attempts=1, wait_seconds=0.2):
                return False
            if self.wait_page(lambda: not self.page_matches(cancel), seconds=2.5):
                return True
            with self.rt.observe(fresh=True):
                if self.rt.stopped or not self.rt.hit(cancel):
                    return False
        return False

    def _modal_ocr_rows(self, roi, *, frame=None, skip_main_check=False):
        """Capture non-main modal OCR rows within one observation frame."""
        with self.rt.observe():
            image = self.rt.frame() if frame is None else frame
            if image is None or (not skip_main_check and self.rt.hit("MaaNikki_MainDetected", image=image)):
                return None
            ocr = self.rt.recognize(
                "MaaNikki_Daily_OCR",
                {"roi": roi, "expected": ".+", "threshold": 0.4},
                image=image,
            )
        if not ocr:
            return None
        return (
            getattr(ocr, "all_results", None)
            or getattr(ocr, "filtered_results", None)
            or [getattr(ocr, "best_result", None)]
        )

    def expired_notice_confirm_box(self, *, frame=None):
        rows = self._modal_ocr_rows(EXPIRED_NOTICE_ROI, frame=frame)
        return find_expired_notice_confirm_box(rows) if rows is not None else None

    def dismiss_expired_notice(self, *, box=None):
        """Dismiss the item-expiry notice modal by clicking its centered Confirm button."""
        if self._dismissing_notice:
            return None
        target = box if box is not None else self.expired_notice_confirm_box()
        if target is None:
            return None
        self._dismissing_notice = True
        self.rt.log("检测到道具过期提示弹窗，正在点击确认关闭。")
        try:
            return dismiss_click_modal(
                self.rt,
                detect=self.expired_notice_confirm_box,
                click=self.click_box,
                initial_target=target,
            )
        finally:
            self._dismissing_notice = False

    def blessing_decompose_tutorial_target(self, *, frame=None):
        with self.rt.observe():
            image = self.rt.frame() if frame is None else frame
            if image is None or self.rt.hit("MaaNikki_MainDetected", image=image):
                return None
            if not self.rt.hit("MaaNikki_Blessing_DecomposeReady", image=image):
                return None
            for roi in (BLESSING_DECOMPOSE_TUTORIAL_ROI, BLESSING_DECOMPOSE_TUTORIAL_STEP2_ROI):
                ocr = self.rt.recognize(
                    "MaaNikki_Daily_OCR",
                    {"roi": roi, "expected": ".+", "threshold": 0.4},
                    image=image,
                )
                if not ocr:
                    continue
                rows = (
                    getattr(ocr, "all_results", None)
                    or getattr(ocr, "filtered_results", None)
                    or [getattr(ocr, "best_result", None)]
                )
                hit = find_blessing_decompose_tutorial_target(rows)
                if hit is not None:
                    return hit
        return None

    def dismiss_blessing_decompose_tutorial(self, *, target=None):
        """Dismiss the first-time blessing decomposition spotlight tutorial sequentially."""
        if self._dismissing_decompose_tutorial:
            return None
        resolved = target if target is not None else self.blessing_decompose_tutorial_target()
        if resolved is None:
            return None
        self._dismissing_decompose_tutorial = True
        self.rt.log("检测到祝福闪光分解引导提示，正在点击关闭。")
        try:
            next_target = None
            for attempt in range(6):
                if self.rt.stopped:
                    return False
                if attempt > 0:
                    if next_target is not None:
                        resolved, next_target = next_target, None
                    else:
                        with self.rt.observe(fresh=True):
                            resolved = self.blessing_decompose_tutorial_target()
                        if resolved is None:
                            return True
                if not self.rt.action("Click", target=resolved):
                    return False
                clear = 0
                check_deadline = time.monotonic() + 2.0
                while not self.rt.stopped and time.monotonic() < check_deadline:
                    with self.rt.observe(fresh=True):
                        if self.rt.hit("MaaNikki_MainDetected"):
                            return True
                        current_target = self.blessing_decompose_tutorial_target()
                    if current_target is not None:
                        clear = 0
                        if current_target != resolved:
                            next_target = current_target
                            break
                    else:
                        clear += 1
                        if clear >= 3:
                            return True
                    if not self.rt.pause(0.25):
                        return False
            return False
        finally:
            self._dismissing_decompose_tutorial = False

    def safe_area_confirm_box(self, *, frame=None):
        rows = self._modal_ocr_rows(SAFE_AREA_MODAL_ROI, frame=frame)
        return find_safe_area_confirm_box(rows) if rows is not None else None

    def fishing_quit_confirm_box(self, *, frame=None):
        rows = self._modal_ocr_rows(FISHING_QUIT_MODAL_ROI, frame=frame)
        return find_fishing_quit_confirm_box(rows) if rows is not None else None

    def dismiss_fishing_quit_confirm(self, *, box=None):
        """Confirm exiting fishing mode via the right-hand Confirm button on '退出钓鱼'."""
        if getattr(self, "_dismissing_fishing_quit", False):
            return None
        target = box if box is not None else self.fishing_quit_confirm_box()
        if target is None:
            return None
        self._dismissing_fishing_quit = True
        self.rt.log("检测到退出钓鱼确认弹窗，正在点击确认返回主界面。", detail=True)
        try:
            return dismiss_click_modal(
                self.rt,
                detect=self.fishing_quit_confirm_box,
                click=self.click_box,
                initial_target=target,
            )
        finally:
            self._dismissing_fishing_quit = False

    def disconnect_notice_box(self, *, frame=None):
        rows = self._modal_ocr_rows(DISCONNECT_NOTICE_ROI, frame=frame)
        if rows is None:
            return None
        box, kind = _find_disconnect_notice_detail(rows)
        if box is not None and kind is not None:
            self._last_disconnect_kind = kind
        return box

    def network_notice_box(self, *, frame=None):
        rows = self._modal_ocr_rows(DISCONNECT_NOTICE_ROI, frame=frame)
        return find_network_notice_confirm_box(rows) if rows is not None else None

    def dismiss_network_notice(self, *, box=None):
        """Close the 「网络状况不佳，请稍后再试」 notice with its 确认 and wait until it is gone."""
        target = box if box is not None else self.network_notice_box()
        if target is None:
            return None
        self.rt.log("检测到「网络状况不佳」提示，正在点击确认后继续。")
        for attempt in range(3):
            if self.rt.stopped:
                return False
            if attempt > 0:
                with self.rt.observe(fresh=True):
                    target = self.network_notice_box()
                if target is None:
                    return True
            if not self.click_box(target):
                return False
            if not self.rt.pause(0.8):
                return False
            with self.rt.observe(fresh=True):
                if self.network_notice_box() is None:
                    return True
        return False

    def blessing_overflow_cancel_box(self, *, frame=None):
        rows = self._modal_ocr_rows(BLESSING_OVERFLOW_MODAL_ROI, frame=frame)
        return find_blessing_overflow_cancel_box(rows) if rows is not None else None

    def missing_resource_modal(self, *, frame=None):
        rows = self._modal_ocr_rows(MISSING_RESOURCE_MODAL_ROI, frame=frame)
        return find_missing_resource_modal(rows) if rows is not None else None

    def dismiss_missing_resource_modal(self, *, info=None):
        """Close the v3.0 missing region resource modal via its top-right × button."""
        if self._dismissing_missing_resource:
            return None
        resolved = info if info is not None else self.missing_resource_modal()
        if resolved is None:
            return None
        self._dismissing_missing_resource = True
        close_target = resolved.get("close_target") or list(MISSING_RESOURCE_CLOSE_TARGET)
        try:
            return dismiss_click_modal(
                self.rt,
                detect=self.missing_resource_modal,
                click=lambda _: self.rt.action("Click", target=close_target),
                initial_target=resolved,
            )
        finally:
            self._dismissing_missing_resource = False

    def dismiss_blessing_overflow(self, *, box=None):
        """Dismiss the Eureka overflow warning modal by clicking its left Cancel button."""
        if self._dismissing_blessing_overflow:
            return None
        target = box if box is not None else self.blessing_overflow_cancel_box()
        if target is None:
            return None
        self._dismissing_blessing_overflow = True
        try:
            return dismiss_click_modal(
                self.rt,
                detect=self.blessing_overflow_cancel_box,
                click=self.click_box,
                initial_target=target,
            )
        finally:
            self._dismissing_blessing_overflow = False

    def abort_on_disconnect(self):
        """Stop the task queue cleanly when a disconnect, relogin, or hotfix-restart modal appears."""
        from task_control import TaskStopped, active_session
        if self.rt.navigation_inputs:
            self.rt.navigation_inputs.release()
        if self._last_disconnect_kind == "update_restart":
            message = "检测到游戏热更新重启提示，后续任务已停止。请重启游戏后再运行。"
        else:
            message = "检测到游戏断线或需要重新登录提示，后续任务已停止。请重新进入游戏后再运行。"
        session = active_session()
        if session is not None:
            session.game_disconnected(message=message)
        self.rt.diagnostic("game_disconnected", message)
        self.rt.log(message)
        try:
            self.rt.context.tasker.post_stop()
        except Exception:
            pass
        raise TaskStopped(message)

    def dismiss_safe_area_return(self, *, box=None, event=lambda value: None):
        """Confirm the safe-area return modal and wait for main world recovery."""
        if self.rt.stopped:
            return None
        target = box if box is not None else self.safe_area_confirm_box()
        if target is None:
            return None
        if self.rt.navigation_inputs:
            self.rt.navigation_inputs.release()
        self.rt.log("检测到返回安全区域提示弹窗，正在点击确认返回。")
        if box is None:
            target = self.safe_area_confirm_box()
            if target is None:
                return None
        self.revived = True
        deadline = time.monotonic() + 15
        loading_remaining = 60.0
        clicks, last_click_at, need_click = 0, 0.0, True
        restored = False
        pending_box = target
        while not self.rt.stopped and time.monotonic() < deadline:
            observed_at = time.monotonic()
            if pending_box is not None:
                clicked = bool(self.click_box(pending_box))
                pending_box = None
                clicks += 1
                last_click_at = time.monotonic()
                need_click = False
                if not clicked:
                    break
                continue
            with self.rt.observe(fresh=True):
                reward_overlay = self.page_matches("MaaNikki_RewardOverlayReady")
                skip_prompt = not reward_overlay and self.rt.hit("MaaNikki_Energy_SkipReward")
                main_ready = not reward_overlay and not skip_prompt and self.page_matches("MaaNikki_MainDetected")
                loading = (
                    not reward_overlay
                    and not skip_prompt
                    and not main_ready
                    and self.asset("IconUILoading", threshold=0.99, method=cv2.TM_CCORR_NORMED)
                )
                revive_ready = (
                    not reward_overlay
                    and not skip_prompt
                    and not main_ready
                    and not loading
                    and self.rt.hit("MaaNikki_Navigation_ReviveButton")
                )
                confirm_box = (
                    None
                    if (reward_overlay or skip_prompt or main_ready or loading or revive_ready)
                    else self.safe_area_confirm_box()
                )
            if reward_overlay:
                if self.dismiss_reward() is not True:
                    break
                need_click = True
                continue
            if skip_prompt:
                if not self.rt.key("skip", 0.5):
                    break
                need_click = True
                continue
            if main_ready:
                remaining = min(2.0, max(0.5, deadline - time.monotonic()))
                if self.wait_page("MaaNikki_MainDetected", seconds=remaining):
                    if self.dismiss_reward() is False:
                        break
                    if self.page_matches("MaaNikki_MainDetected"):
                        restored = True
                        break
                continue
            if loading:
                if loading_remaining <= 0:
                    break
                if not self.rt.pause(min(0.5, loading_remaining)):
                    break
                elapsed = time.monotonic() - observed_at
                loading_remaining -= elapsed
                deadline += elapsed
                continue
            if revive_ready:
                revived = self.revive(event)
                if revived is not None:
                    event({
                        "type": "safe_area_return",
                        "success": bool(revived),
                        "attempts": clicks,
                        "handoff": "revive",
                    })
                    return bool(revived)
                continue
            if confirm_box is not None and clicks < 3 and (need_click or time.monotonic() - last_click_at >= 1.5):
                clicked = bool(self.click_box(confirm_box))
                clicks += 1
                last_click_at = time.monotonic()
                need_click = False
                if not clicked:
                    break
                continue
            if not self.rt.pause(0.25):
                break
        event({"type": "safe_area_return", "success": restored, "attempts": clicks})
        if not restored and not self.rt.stopped:
            self.rt.diagnostic("safe_area_return", "未能确认返回安全区域并回到主界面。")
        return restored

    def recover_world_scene(self, event=lambda value: None):
        """Recover from death or safe-area return prompts back to the main world."""
        revived = self.revive(event)
        if revived is not None:
            return revived
        returned = self.dismiss_safe_area_return(event=event)
        if returned is not None:
            return returned
        if self.disconnect_notice_box() is not None:
            self.abort_on_disconnect()
        return None

    def revive_button(self):
        with self.rt.observe(fresh=True):
            if self.rt.hit("MaaNikki_MainDetected"):
                return None
            button = self.rt.recognize("MaaNikki_Navigation_ReviveButton")
            box = getattr(getattr(button, "best_result", None), "box", None)
        return box if button and button.hit else None

    def revive(self, event=lambda value: None):
        """Return None for other pages; every death screen offers the same button."""
        if self.rt.stopped or self.revive_button() is None:
            return None
        if self.rt.navigation_inputs:
            self.rt.navigation_inputs.release()
        self.rt.log("角色倒下，正在复活。")
        if self.revive_button() is None:
            return None
        self.revived = True
        deadline = time.monotonic() + 60
        clicks, last_click_at, need_click = 0, 0.0, True
        restored = False
        while not self.rt.stopped and time.monotonic() < deadline:
            with self.rt.observe(fresh=True):
                tutorial_started = time.monotonic()
                tutorial = self.dismiss_tutorial()
                if tutorial is False:
                    break
                if tutorial:
                    deadline += time.monotonic() - tutorial_started
                    need_click = True
                    continue
                reward_overlay = self.page_matches("MaaNikki_RewardOverlayReady")
                skip_prompt = not reward_overlay and self.rt.hit("MaaNikki_Energy_SkipReward")
                main_ready = not reward_overlay and not skip_prompt and self.page_matches("MaaNikki_MainDetected")
                button = (
                    None
                    if reward_overlay or skip_prompt or main_ready
                    else self.rt.recognize("MaaNikki_Navigation_ReviveButton")
                )
                box = getattr(getattr(button, "best_result", None), "box", None) if button and button.hit else None
            if reward_overlay:
                if self.dismiss_reward() is not True:
                    break
                event({"type": "revive_reward_dismissed"})
                need_click = True
                continue
            if skip_prompt:
                if not self.rt.key("skip", 0.5):
                    break
                event({"type": "revive_reward_dismissed"})
                need_click = True
                continue
            if main_ready:
                remaining = min(2.0, max(0.5, deadline - time.monotonic()))
                if self.wait_page("MaaNikki_MainDetected", seconds=remaining):
                    if self.dismiss_reward() is False:
                        break
                    if self.page_matches("MaaNikki_MainDetected"):
                        restored = True
                        break
                continue
            if box is not None and clicks < 5 and (need_click or time.monotonic() - last_click_at >= 1.5):
                clicked = bool(self.click_box(box))
                clicks += 1
                last_click_at = time.monotonic()
                need_click = False
                event({"type": "revive", "clicked": clicked, "attempt": clicks})
                if not clicked:
                    break
                continue
            if not self.rt.pause(0.25):
                break
        event({"type": "revive_recovered", "success": restored, "attempts": clicks})
        if not restored and not self.rt.stopped:
            self.rt.diagnostic("revive", "未能完成复活并返回主界面。")
        return restored

    def _classify_blocking_modal(self):
        """Check OCR-identified blocking modals in strict priority order."""
        modal_overrides = any(
            name in self.__dict__
            for name in (
                "safe_area_confirm_box",
                "fishing_quit_confirm_box",
                "expired_notice_confirm_box",
                "disconnect_notice_box",
                "network_notice_box",
                "blessing_overflow_cancel_box",
                "missing_resource_modal",
            )
        )
        if modal_overrides:
            checks = (
                ("safe_area_return", self.safe_area_confirm_box),
                ("fishing_quit_confirm", self.fishing_quit_confirm_box),
                ("expired_notice", self.expired_notice_confirm_box),
                ("disconnect_notice", self.disconnect_notice_box),
                ("network_notice", self.network_notice_box),
                ("decompose_tutorial", self.blessing_decompose_tutorial_target),
                ("blessing_overflow", self.blessing_overflow_cancel_box),
                ("missing_resource", self.missing_resource_modal),
            )
            for name, probe in checks:
                hit = probe()
                if hit is not None:
                    return name, hit
            return "unknown", None

        # All centered modal ROIs lie inside CENTER_MODAL_OCR_ROI and each
        # parser enforces its own screen-space coordinate anchors; scan once.
        center_rows = self._modal_ocr_rows(CENTER_MODAL_OCR_ROI, skip_main_check=True)
        if center_rows is not None:
            safe_area_box = find_safe_area_confirm_box(center_rows)
            if safe_area_box is not None:
                return "safe_area_return", safe_area_box
            fishing_quit_box = find_fishing_quit_confirm_box(center_rows)
            if fishing_quit_box is not None:
                return "fishing_quit_confirm", fishing_quit_box
            expired_notice_box = find_expired_notice_confirm_box(center_rows)
            if expired_notice_box is not None:
                return "expired_notice", expired_notice_box
            disconnect_notice_box, disconnect_kind = _find_disconnect_notice_detail(center_rows)
            if disconnect_notice_box is not None:
                if disconnect_kind is not None:
                    self._last_disconnect_kind = disconnect_kind
                return "disconnect_notice", disconnect_notice_box
            network_notice_box = find_network_notice_confirm_box(center_rows)
            if network_notice_box is not None:
                return "network_notice", network_notice_box
        decompose_tutorial_target = self.blessing_decompose_tutorial_target()
        if decompose_tutorial_target is not None:
            return "decompose_tutorial", decompose_tutorial_target
        if center_rows is not None:
            blessing_overflow_box = find_blessing_overflow_cancel_box(center_rows)
            if blessing_overflow_box is not None:
                return "blessing_overflow", blessing_overflow_box
            missing_resource_info = find_missing_resource_modal(center_rows)
            if missing_resource_info is not None:
                return "missing_resource", missing_resource_info
        return "unknown", None

    def _dispatch_blocking_modal(self, page: str, payload, event) -> bool:
        """Dismiss a classified blocking modal page. Returns False on failure."""
        handlers = {
            "reward_overlay": lambda: self.dismiss_reward(allow_upgrade_result=True) is True,
            "realm_confirm": lambda: self.dismiss_realm_confirm() is True,
            "reward": lambda: bool(self.rt.key("skip", 0.5)),
            "expired_notice": lambda: self.dismiss_expired_notice(box=payload) is True,
            "network_notice": lambda: self.dismiss_network_notice(box=payload) is True,
            "safe_area_return": lambda: self.dismiss_safe_area_return(box=payload, event=event) is True,
            "fishing_quit_confirm": lambda: self.dismiss_fishing_quit_confirm(box=payload) is True,
            "decompose_tutorial": lambda: self.dismiss_blessing_decompose_tutorial(target=payload) is True,
            "blessing_overflow": lambda: self.dismiss_blessing_overflow(box=payload) is True,
            "missing_resource": lambda: self.dismiss_missing_resource_modal(info=payload) is True,
        }
        handler = handlers.get(page)
        return bool(handler()) if handler is not None else False
