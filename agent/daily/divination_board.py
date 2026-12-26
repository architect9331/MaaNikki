"""Screen recognition and one-step planning for 真真占卜 at 1280×720."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import re

import cv2
import numpy as np

from vision import read_image
from .settings import ROOT

ASSETS = ROOT / "resource/image/game/divination"
COLS = (409, 501, 594, 686, 779, 871)
ROWS = (149, 241, 334, 426, 519, 611)
CENTERS = tuple((x, y) for y in ROWS for x in COLS)
# Median BGR of the card background strips, away from the glyph.
PALETTE = np.array(((91, 82, 123), (71, 95, 117), (131, 98, 66),
                    (108, 104, 60), (133, 82, 104)))
# Row order in cards.png. Reward art varies, but only effect cards change coverage.
GLYPHS = ("square", "left", "right", "down", "crystal", "star", "row", "step",
          "double", "up", "thread", "column", "cross", "leaf", "ball", "flower", "bud")
SKILLS = {"column": (1042, 260), "row": (1042, 394), "square": (1042, 527)}
COST = {"": 0, "column": 10, "row": 10, "square": 15}
DIRECTIONS = {"up": -6, "down": 6, "left": -1, "right": 1}
VALID_GOALS = frozenset((40, 60, 80, 100, 120, 150))
UNLOCKED_TEXT_RE = re.compile(r"线索已达上限|已达上限|已解锁线索")


@lru_cache(maxsize=32)
def template(name):
    image = read_image(ASSETS / (name + ".png"), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError(f"真真占卜识别资源缺失：{name}")
    return image


@lru_cache(maxsize=1)
def _card_templates():
    """Pre-split 56x56 glyph templates and 4x downsampled unit-norm coarse matrix."""
    refs = tuple(np.ascontiguousarray(r) for r in np.split(template("cards"), len(GLYPHS)))
    small = np.stack(
        [r.reshape(14, 4, 14, 4).mean(axis=(1, 3), dtype=np.float32).ravel() for r in refs],
        axis=0,
    )
    small -= small.mean(axis=1, keepdims=True)
    norms = np.sqrt(np.einsum("ij,ij->i", small, small))
    small /= np.maximum(norms[:, None], 1e-6)
    return refs, np.ascontiguousarray(small.T), GLYPHS.index("ball")


def match(gray, ref):
    result = cv2.matchTemplate(gray, ref, cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(result)
    return score, (x + ref.shape[1] // 2, y + ref.shape[0] // 2)


def find(gray, name, roi, threshold=.72):
    x, y, w, h = roi
    score, (dx, dy) = match(gray[y:y+h, x:x+w], template(name))
    if score >= threshold:
        return x + dx, y + dy
    return None


def remaining(gray):
    """Never infer remaining clues from the enabled 'again' button."""
    if not (find(gray, "result", (766, 161, 250, 109))
            and find(gray, "revealed", (688, 290, 194, 70))
            and find(gray, "remaining", (788, 512, 180, 62))
            and find(gray, "exit", (747, 551, 132, 63))):
        return None
    patch = gray[529:557, 947:974]
    scores = sorted(((match(patch, ref)[0], n)
                     for n, ref in enumerate(np.split(template("counts"), 3))), reverse=True)
    if scores[0][0] >= .76 and scores[0][0] - scores[1][0] >= .07:
        return scores[0][1]
    return None


def on_board(gray):
    return bool(find(gray, "title", (43, 3, 175, 65))
                and find(gray, "moves", (510, 28, 260, 68)))


def neighbors(i):
    r, c = divmod(i, 6)
    return {y*6+x for y, x in ((r-1, c), (r+1, c), (r, c-1), (r, c+1))
            if 0 <= y < 6 and 0 <= x < 6}


def area(i, effect):
    r, c = divmod(i, 6)
    if effect == "square":
        return {y*6+x for y in range(max(0, r-1), min(6, r+2))
                for x in range(max(0, c-1), min(6, c+2))}
    cells = {i}
    if effect in ("row", "cross"):
        cells.update(range(r*6, r*6+6))
    if effect in ("column", "cross"):
        cells.update(range(c, 36, 6))
    if effect in DIRECTIONS:
        cells.update({i+DIRECTIONS[effect]} & neighbors(i))
    return cells


@dataclass(frozen=True)
class Move:
    index: int
    cells: frozenset[int]
    skill: str = ""


@dataclass(frozen=True)
class Rewards:
    """Direct rewards only. Footprints trigger extra draws after the refill."""

    footprints: int
    insight_delta: int
    bling: int
    thread: int
    materials: int

    @property
    def gifts(self):
        # Count one base drop per star/thread/plant. No item-specific preference.
        return self.bling // 20 + self.thread + self.materials


@dataclass(frozen=True)
class Board:
    colors: tuple[int, ...]
    icons: tuple[str, ...]
    skills: tuple[str, ...]
    unlocked: bool
    moves: int
    insight: int
    progress: tuple[int, int] | None

    def impact(self, i):
        # Only tapping the ball seeds all four neighbouring color groups.
        group = {i}
        pending = [i]
        while pending:
            j = pending.pop()
            for k in neighbors(j) - group:
                if self.icons[j] == "ball" or self.colors[k] == self.colors[j]:
                    group.add(k)
                    pending.append(k)
        pending = list(group)
        while pending:
            j = pending.pop()
            extra = area(j, self.icons[j]) - group
            group.update(extra)
            pending.extend(extra)
        return frozenset(group)

    def candidates(self):
        for i in range(36):
            yield Move(i, self.impact(i))
        # Each line has just one representative. Never try clipped squares.
        for skill, targets in (("column", range(6)), ("row", range(0, 36, 6)),
                               ("square", (r*6+c for r in range(1, 5) for c in range(1, 5)))):
            if skill in self.skills and self.insight >= COST[skill]:
                for i in targets:
                    yield Move(i, frozenset(area(i, skill)), skill)

    def rewards(self, move):
        icons = [self.icons[i] for i in move.cells]
        multiplier = 2 if "double" in icons else 1
        return Rewards(
            footprints=icons.count("step"),
            insight_delta=icons.count("crystal") * multiplier - COST[move.skill],
            bling=icons.count("star") * 20 * multiplier,
            thread=icons.count("thread") * multiplier,
            materials=sum(icons.count(kind) for kind in ("leaf", "flower", "bud")) * multiplier,
        )

    def follows(self, previous, move):
        """Reject old frames, partial refills and missing unlock confirmations."""
        if self.icons == previous.icons and self.colors == previous.colors:
            return False
        if self.unlocked != (previous.unlocked or "ball" in previous.icons):
            return False
        refreshed = "ball" in self.icons
        # The shuffle at the goal grants one extra read. Skills do not spend one.
        expected = previous.moves - int(not move.skill) + int(refreshed)
        if self.moves != expected:
            return False
        if self.progress:
            done, goal = self.progress
            if (not previous.progress or goal != previous.progress[1]
                    or done < previous.progress[0] + len(move.cells)):
                return False
        if move.skill:
            reward = previous.rewards(move)
            expected = previous.insight + reward.insight_delta
            return self.insight == expected or (reward.footprints > 0 and self.insight > expected)
        return self.insight >= previous.insight

    def estimate_footprint_thread(self, move: Move, reward: Rewards) -> float:
        """Conservative (0.5x expected) estimate of thread cleared by footprint cascades."""
        if reward.footprints <= 0:
            return 0.0
        rem_cells = 36 - len(move.cells)
        if rem_cells <= 0:
            return 0.0
        rem_thread = sum(1 for i in range(36) if i not in move.cells and self.icons[i] == "thread")
        expected = min(rem_thread, (rem_thread / rem_cells) * 6.5) * reward.footprints
        return 0.5 * expected

    def choose(self, *, prefer_thread: bool = False) -> Move:
        """Secure the clue/prophecy refresh first, then maximize gifts (or thread)."""
        if self.moves <= 0:
            raise ValueError("本局解读次数已用尽")
        if "ball" in self.icons:
            i = self.icons.index("ball")
            return Move(i, self.impact(i))
        if not self.unlocked and not self.progress:
            raise ValueError("缺少好运预言进度")

        # Always pursue the prophecy refresh before unlocking: hitting 40/60/80/100
        # refills the entire board at ~38% thread weight plus an extra move.
        gap = 0 if self.unlocked else self.progress[1] - self.progress[0]
        options = [(m, self.rewards(m)) for m in self.candidates()]
        if gap:
            # A footprint resolves only after the refill. Never count it toward
            # a guaranteed finish, even if two footprints are showing.
            finish = [(m, y) for m, y in options if len(m.cells) >= gap]
            if finish:
                if prefer_thread:
                    return max(finish, key=lambda p: (bool(p[0].skill), p[1].thread,
                                                      p[1].insight_delta, p[1].gifts,
                                                      len(p[0].cells)))[0]
                return max(finish, key=lambda p: (bool(p[0].skill), p[1].insight_delta,
                                                  p[1].gifts, len(p[0].cells)))[0]

        def value(pair):
            move, reward = pair
            balance = self.insight + reward.insight_delta
            # Soft tie-breakers only. Earned insight cannot fund another skill
            # after spending the last normal read.
            credit = 0
            if move.skill or self.moves > 1:
                credit = (.35 * reward.insight_delta + (balance >= COST["row"])
                          + .5 * (balance >= COST["square"]))
            if self.unlocked:
                if prefer_thread:
                    return (12 * reward.thread + 2.5 * reward.footprints
                            + .5 * (reward.bling / 20 + reward.materials)
                            + .25 * len(move.cells) + credit)
                return 2 * reward.gifts + 2 * reward.footprints + .25 * len(move.cells) + credit
            return len(move.cells) + 2 * reward.footprints + credit + .15 * reward.gifts

        normal = max((p for p in options if not p[0].skill), key=value)
        spells = [p for p in options if p[0].skill]
        if not spells:
            return normal[0]
        # Seven direct cards per read is a planning heuristic, not a guaranteed yield.
        behind = gap > self.moves * 7
        if normal[1].footprints >= 2 and self.moves > 1 and not behind:
            return normal[0]

        # Clearing below a combo also moves it. Protect the combo from gravity
        # and unpredictable footprint cascades, not just direct intersection.
        cells = normal[0].cells
        if len(cells) >= 12 and not (gap and self.moves == 1):
            protected = {j for i in cells for j in range(i, 36, 6)}
            spells = [(m, y) for m, y in spells if not (m.cells & protected) and not y.footprints]
        if spells:
            best = max(spells, key=value)
            # Skills cost no ordinary read. Before the last read, or while
            # behind pace, cash in insight and re-evaluate the resulting board.
            if (self.moves == 1 or behind or self.insight >= 20
                    or value(best) + 5 >= value(normal)):
                return best[0]
        return normal[0]


@lru_cache(maxsize=3)
def digits(width, height):
    return tuple(cv2.resize(ref, (width, height), interpolation=cv2.INTER_AREA)
                 for ref in np.split(template("digits"), 10))


def digit(patch, sizes):
    scores = [(max(match(patch, refs[n])[0] for refs in sizes), n) for n in range(10)]
    best, second = sorted(scores, reverse=True)[:2]
    if best[0] >= .69 and best[0] - second[0] >= .055:
        return best[1]
    return None


def read_progress(red):
    # Locate the slash as digit counts shift (0/40, 10/40, 0/100, 12/100, 100/150).
    anchor = find(red, "slash", (192, 342, 42, 29), .78)
    if not anchor:
        return None
    x, y = anchor
    size = (digits(12, 20),)

    def _read(dx):
        if x + dx - 8 < 0 or x + dx + 8 > red.shape[1]:
            return None
        return digit(red[y-12:y+12, x+dx-8:x+dx+8], size)

    l1 = _read(-11)
    r1 = _read(11)
    r2 = _read(23)
    if l1 is None or r1 is None or r2 is None:
        return None
    r3 = _read(35)
    goal = r1*100 + r2*10 + r3 if r3 is not None else r1*10 + r2
    if goal not in VALID_GOALS:
        if r3 is not None and (r1*10 + r2) in VALID_GOALS:
            goal = r1*10 + r2
        else:
            return None

    # Centered text shifts the slash right by ~6px per extra left digit and left
    # by ~6px for 3-digit goals. Reject frames where a tens/hundreds digit is expected but unreadable.
    need_tens = (x > 216) if goal < 100 else (x > 211)
    need_hundreds = goal > 100 and x > 216
    l2 = _read(-23)
    l3 = _read(-35) if (goal > 100 and l2 is not None) else None
    if need_hundreds and (l3 is None or l3 == 0):
        return None
    if l3 is not None and l3 > 0:
        done = l3*100 + l2*10 + l1
    elif need_tens and (l2 is None or l2 == 0):
        return None
    elif l2 is not None and l2 > 0:
        done = l2*10 + l1
    elif l2 == 0:
        return None
    else:
        done = l1
    if 0 <= done < goal:
        return done, goal
    return None


def read_counters(red, gray):
    # The last two reads use red digits, so read the red channel throughout.
    if find(red, "ten", (726, 48, 42, 34), .8):
        moves = 10
    else:
        moves = digit(red[49:81, 736:758], (digits(15, 23),))
    if not moves:
        return None
    # Insight briefly pulses larger after a gain. Accept only unambiguous
    # readings consistent with both skill tiers.
    sizes = (digits(11, 18), digits(12, 20))
    units = digit(gray[153:177, 1103:1119], sizes)
    tens = digit(gray[153:177, 1092:1108], sizes)
    if units is None:
        return None
    insight = (tens or 0)*10 + units
    skills = tuple(name for name, (x, y) in SKILLS.items()
                   if np.percentile(gray[y-42:y+42, x-41:x+41], 97) > 140)
    if any((insight >= COST[s]) != (s in skills) for s in SKILLS):
        return None
    return moves, insight, skills


def read_board(image, gray, *, text_reader=None):
    """Reject partial deals, hover highlights and overlays. Caller parks the cursor."""
    if not on_board(gray):
        return None
    unlocked = bool(find(gray, "unlocked", (115, 295, 208, 83)))
    lucky = bool(find(gray, "lucky", (115, 295, 208, 83)))

    # Extract only the 8px top and bottom border strips (4.5x less memory than full 72x72x3).
    edge_strips = np.empty((36, 16, 72, 3), dtype=image.dtype)
    for i, (x, y) in enumerate(CENTERS):
        edge_strips[i, :8] = image[y-36:y-28, x-36:x+36]
        edge_strips[i, 8:] = image[y+28:y+36, x-36:x+36]
    flat_edges = edge_strips.reshape(36, 1152, 3)
    part_edges = np.partition(flat_edges, (575, 576), axis=1)
    edges = 0.5 * (part_edges[:, 575, :].astype(np.float32) + part_edges[:, 576, :].astype(np.float32))
    distances = np.linalg.norm(edges[:, None] - PALETTE, axis=2)
    min_dists = distances.min(axis=1)
    colors = distances.argmin(axis=1).tolist()

    refs, refs_small_t, ball_idx = _card_templates()
    tiles = np.empty((36, 72, 72), dtype=gray.dtype)
    for i, (x, y) in enumerate(CENTERS):
        tiles[i] = gray[y-36:y+36, x-36:x+36]

    # Stage 1: Vectorized 4x downsampled NCC across all 36 tiles x 25 shifts x 17 glyphs in one GEMM.
    tiles_small = tiles.reshape(36, 18, 4, 18, 4).mean(axis=(2, 4), dtype=np.float32)
    windows = np.lib.stride_tricks.sliding_window_view(tiles_small, (14, 14), axis=(1, 2))
    flat_w = windows.reshape(36 * 25, 196)
    w_zero = flat_w - flat_w.mean(axis=1, keepdims=True)
    w_norms = np.sqrt(np.einsum("ij,ij->i", w_zero, w_zero))
    np.divide(w_zero, w_norms[:, None], out=w_zero, where=w_norms[:, None] > 1e-6)
    w_zero[w_norms <= 1e-6] = 0.0
    coarse = (w_zero @ refs_small_t).reshape(36, 25, len(GLYPHS))
    coarse_best_pos = coarse.argmax(axis=1)
    coarse_max = np.take_along_axis(coarse, coarse_best_pos[:, None, :], axis=1)[:, 0, :]

    icons = []
    n_glyphs = len(GLYPHS)
    for i in range(36):
        tile = tiles[i]
        # The unique bright card has no normal background color.
        if min_dists[i] > 34:
            if lucky and match(tile, refs[ball_idx])[0] >= .62:
                colors[i] = -1
                icons.append("ball")
                continue
            return None

        # Stage 2: Exact full-res verification of top coarse candidates around predicted shift.
        row_c = coarse_max[i]
        order = np.argsort(row_c)[::-1]
        best_k = -1
        best_score = -1.0
        checked = 0
        for k_raw in order:
            k = int(k_raw)
            pos = int(coarse_best_pos[i, k])
            sy, sx = divmod(pos, 5)
            y0 = max(0, sy * 4 - 4)
            x0 = max(0, sx * 4 - 4)
            y1 = min(72, sy * 4 + 60)
            x1 = min(72, sx * 4 + 60)
            sc = cv2.minMaxLoc(cv2.matchTemplate(tile[y0:y1, x0:x1], refs[k], cv2.TM_CCOEFF_NORMED))[1]
            if sc > best_score:
                best_score = sc
                best_k = k
            checked += 1
            # Early exit once top candidate clears 0.70 with strong coarse separation from next candidate.
            if best_score >= .7 and (
                checked >= 3
                or (checked == 1 and row_c[order[0]] - row_c[order[1]] >= .12)
                or (checked == 2 and row_c[order[1]] - row_c[order[2]] >= .10)
            ):
                break
            if checked >= 4 and best_score < .55:
                break

        if best_score < .7:
            # Exact full-tile fallback on top candidates in case of boundary shift >4px.
            for k_raw in order[:6]:
                k = int(k_raw)
                sc = cv2.minMaxLoc(cv2.matchTemplate(tile, refs[k], cv2.TM_CCOEFF_NORMED))[1]
                if sc > best_score:
                    best_score = sc
                    best_k = k
        if best_score < .7 or best_k == ball_idx or best_k < 0:
            return None
        icons.append(GLYPHS[best_k])
    if icons.count("ball") != int(lucky):
        return None
    counters = read_counters(image[:, :, 2], gray)
    if not counters or (lucky and unlocked):
        return None
    moves, insight, skills = counters
    progress = None if lucky or unlocked else read_progress(image[:, :, 2])
    if not (lucky or unlocked or progress) and text_reader is not None:
        # Round 4+ (clues exhausted) displays '线索已达上限' in the unlocked label slot
        # after popping the prophecy ball instead of '已解锁线索'.
        label = re.sub(r"\s+", "", text_reader([115, 295, 208, 83], image) or "")
        if UNLOCKED_TEXT_RE.search(label):
            unlocked = True
    if not (lucky or unlocked or progress):
        return None
    return Board(tuple(colors), tuple(icons), skills, unlocked, moves, insight, progress)
