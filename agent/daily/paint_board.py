"""Read the paint stall UI from the framework's 1280×720 capture."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import re

import cv2
import numpy as np

from vision import read_image
from .settings import ROOT

ASSETS = ROOT / "resource/image/game/paint"
# Four central cans, in the order used for a fresh round. Contents are hidden.
CANS = ((610, 380, 690, 475), (723, 248, 794, 330),
        (855, 246, 932, 330), (769, 382, 848, 478))
WEEKLY_CAP = 30000
BANK_ROI = (1010, 54, 140, 43)
CONFIRM_ROI = (670, 419, 145, 80)
QUESTION_ROI = (423, 292, 432, 73)
# Match two short adjacent slices of "是否立即结束本次创作" so ~2% font-advance
# drift across resolutions/DPIs cannot accumulate across the full 357 px line
# or break when the trailing word wraps differently.
QUESTION_SLICES = ((0, 101), (100, 201))
QUESTION_SCALES = (1.0, 0.96, 1.04)
_QUESTION_GAP = ((QUESTION_SLICES[1][0] + QUESTION_SLICES[1][1])
                 - (QUESTION_SLICES[0][0] + QUESTION_SLICES[0][1])) / 2
_question_cache = None


@lru_cache(maxsize=32)
def template(name):
    ref = read_image(ASSETS / f"{name}.png", cv2.IMREAD_GRAYSCALE)
    if ref is None:
        raise ValueError(f"缺少彩桶识别资源 {name}")
    return ref


def match(patch, ref):
    _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(patch, ref, cv2.TM_CCOEFF_NORMED))
    return score, x + ref.shape[1]//2, y + ref.shape[0]//2


def find(gray, name, roi, threshold=.76):
    x, y, w, h = roi
    score, dx, dy = match(gray[y:y+h, x:x+w], template(name))
    if score >= threshold:
        return x+dx, y+dy
    return None


def highlighted(image, can):
    """Check both bright vertical outlines, ignoring the moving cursor inside."""
    left, top, right, bottom = can
    for x in (left, right):
        strip = image[top+9:bottom-9, x-6:x+7]
        bright = (strip[:, :, 1] > 139) & (strip[:, :, 2] > 148)
        if np.mean(bright.any(axis=1)) < .58:
            return False
    return True


def progress(gray):
    """Number of yellow cans already collected. Never act during purple or fades."""
    if (gray[30:55, 670:751].max() < 185
            or not find(gray, "purple", (722, 28, 34, 30), .85)
            or not find(gray, "yellow", (525, 22, 75, 44))):
        return None
    patch = gray[29:55, 597:618]
    scores = sorted(((match(patch, ref)[0], n) for n, ref in
                     enumerate(np.split(template("count"), 5), 2)), reverse=True)
    if scores[0][0] < .8 or scores[0][0] - scores[1][0] < .07:
        return None
    hits = 6 - scores[0][1]
    if hits >= 3 and not (find(gray, "prize", (1010, 23, 101, 47))
                          and find(gray, "bank", BANK_ROI)):
        return None
    return hits


def ready(gray):
    return find(gray, "play", (1120, 662, 120, 56), .68)


def budget_roi(gray):
    coin = find(gray, "coin", (1150, 58, 95, 30), .72)
    if coin:
        return coin[0]+11, coin[1]-12, 1246-coin[0]-11, 24
    return None


def npc_visible(gray):
    # The overhead label ranges from 42 px to about 96 px at the counter.
    ref = template("name")
    return any(match(gray[60:320, 90:1180], cv2.resize(ref, (w, round(w/2.7))))[0] > .75
               for w in (42, 44, 48, 54, 60, 66, 72, 78, 84, 90, 96))


def _question_pairs():
    global _question_cache
    ref = template("question")
    if _question_cache is not None and _question_cache[0] is ref:
        return _question_cache[1]
    pieces = tuple(ref[:, start:end] for start, end in QUESTION_SLICES)
    pairs = []
    for scale in QUESTION_SCALES:
        if scale == 1.0:
            scaled = pieces
        else:
            interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
            scaled = tuple(
                cv2.resize(
                    piece,
                    (max(1, int(round(piece.shape[1] * scale))),
                     max(1, int(round(piece.shape[0] * scale)))),
                    interpolation=interp,
                )
                for piece in pieces
            )
        pairs.append((scale, scaled[0], scaled[1]))
    cached = tuple(pairs)
    _question_cache = (ref, cached)
    return cached


def confirm_button(gray):
    button = find(gray, "confirm", CONFIRM_ROI, .67)
    if not button:
        return None
    x, y, w, h = QUESTION_ROI
    patch = gray[y:y+h, x:x+w]
    ph, pw = patch.shape[:2]
    for scale, seg1, seg2 in _question_pairs():
        if max(seg1.shape[0], seg2.shape[0]) > ph or max(seg1.shape[1], seg2.shape[1]) > pw:
            continue
        s1, x1, y1 = match(patch, seg1)
        if s1 < .76:
            continue
        s2, x2, y2 = match(patch, seg2)
        if s2 >= .76 and abs((x2 - x1) - _QUESTION_GAP * scale) <= 8 and abs(y2 - y1) <= 4:
            return button
    return None


def budget_button(gray):
    # 奖励不足 appears automatically over the dimmed game. Its right-hand
    # button looks just like the regular Esc confirmation.
    if find(gray, "budget_limit", (560, 195, 160, 70), .82) and find(gray, "bank", BANK_ROI):
        return find(gray, "confirm", CONFIRM_ROI, .75)
    return None


@dataclass(frozen=True)
class BudgetPrompt:
    button: tuple[int, int]


@dataclass(frozen=True)
class Result:
    won: bool
    budget_roi: tuple[int, int, int, int]
    leave: tuple[int, int]
    retry: tuple[int, int] | None


def result(gray):
    won = bool(find(gray, "won", (500, 185, 290, 90)))
    # Early purple hits show 「创作失败」; losing after entering 越界开场 shows 「黯然收场」
    # in the same title ROI with identical remaining-budget and exit/retry layout.
    if not won and not (find(gray, "lost", (496, 255, 290, 98))
                        or find(gray, "lost_late", (496, 255, 290, 98))):
        return None
    y = 519 if won else 452
    # Retry can remain visible at zero. Also accept a centered exit.
    leave = find(gray, "leave", (476, y-31, 207, 62), .66)
    retry = find(gray, "retry", (679, y-31, 135, 62), .66)
    # The text group is centered. Its origin changes with the number of digits.
    # Semi-transparent white text over bright scene props can dip slightly below
    # the default 0.76 template score; the title, leave button, coin icon, and
    # subsequent OCR still gate this screen tightly.
    label = find(gray, "remaining", (500, 529 if won else 382, 310, 49), .68)
    if not label or not leave:
        return None
    x, y = label
    coin = find(gray, "coin", (x+48, y-14, 27, 29), .73)
    if not coin:
        return None
    return Result(won, (coin[0]+11, coin[1]-12, 54, 24), leave, retry)


def round_end(gray):
    button = budget_button(gray)
    return BudgetPrompt(button) if button else result(gray)


def _tight_number_roi(image, roi):
    """Trim trailing dark background right of short white numbers (e.g. '0').

    With only_rec=True and 320px width padding, ~40px of patterned tablecloth to
    the right of a single digit '0' can be decoded as spurious trailing letters.
    """
    x, y, w, h = roi
    if image is None or w <= 14 or h <= 4:
        return roi
    crop = cv2.cvtColor(image[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY)
    band = crop[2:h-2, :]
    xs = np.flatnonzero((band >= 175).any(axis=0))
    if xs.size == 0:
        return roi
    end = int(xs[0])
    for idx in xs[1:]:
        if int(idx) - end >= 7:
            break
        end = int(idx)
    left = max(0, int(xs[0]) - 2)
    right = min(w, end + 4)
    tight_w = max(12, right - left)
    if tight_w >= w:
        return roi
    return (x + left, y, tight_w, h)


def amount(rt, image, roi):
    # The crop starts after the coin. Use recognition only for short amounts
    # (especially zero), which the text detector can skip. Try the full ROI
    # first so multi-digit balances cannot be truncated by a wide digit gap;
    # fall back to the trimmed crop only when trailing background causes OCR
    # to fail (e.g. '0PS'/'0RS' on single digit '0').
    tight = _tight_number_roi(image, roi)
    candidates = (roi, tight) if tight != roi else (roi,)
    for box in candidates:
        data = rt.recognize("MaaNikki_Daily_OCR", {
            "roi": list(box), "only_rec": True, "expected": "^[0-9,，]+$", "threshold": .85,
        }, image=image)
        if data and data.hit:
            text = re.sub(r"[,，]", "", data.best_result.text.strip())
            if re.fullmatch(r"0|[1-9][0-9]{0,4}", text) and int(text) <= WEEKLY_CAP:
                return int(text)
    return None
