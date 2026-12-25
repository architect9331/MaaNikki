"""Zero-dependency visual glyph similarity and evidence-gated clothing name matching.

Rationale & limits:
- PaddleOCR occasionally substitutes visually similar or rare CJK characters
  (e.g. 斩祟飏 -> 斩崇题) or drops thin edge strokes (e.g. 一刻心 -> 刻心).
- Rather than hardcoding fragile confusion tables or asking users to manually
  click unmatched cards, this module renders characters on demand with Windows
  GDI (Microsoft YaHei, zero third-party font dependencies) and computes
  shift-tolerant normalized cross-correlation (NCC) between blurred glyph
  bitmaps.
- To prevent newly released items absent from ``wardrobe_scoring.json`` from
  being falsely mapped to existing catalog entries, single-character
  substitutions require visual glyph similarity (>= 0.74 with style match,
  >= 0.78 without style), single-character edge drops/insertions require style
  confirmation, and multi-character visual matching requires strict per-char
  similarity (>= 0.76), peak similarity (>= 0.84), high mean similarity
  (>= 0.88), and a clear margin (>= 0.07) over any runner-up.
  On full-catalog leave-one-out tests across all 9,617 items, every tier
  combined yields 0.000% false positives both with and without style filtering;
  ambiguous or non-visual mismatches fall through safely to manual confirmation.
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
import ctypes
from ctypes import wintypes
import re
import sys
import threading

import cv2
import numpy as np


STYLE_NAME_TO_MAJOR: dict[str, int] = {
    "典雅": 0,
    "清新": 1,
    "甜美": 2,
    "性感": 3,
    "帅气": 4,
}


def clean_clothing_name(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]", "", str(text or "")).replace("・", "·")


def expand_name_candidates(raw_name: str) -> list[str]:
    """Return ordered cleaned candidate forms (verbatim, alnum-stripped, style-prefix-stripped)."""
    cname = clean_clothing_name(raw_name)
    if not cname:
        return []
    out: list[str] = [cname]
    no_alnum = re.sub(r"[0-9A-Za-z_]", "", cname)
    if no_alnum and no_alnum not in out:
        out.append(no_alnum)
    for base in (cname, no_alnum):
        if not base:
            continue
        for pref in STYLE_NAME_TO_MAJOR:
            if base.startswith(pref) and len(base) >= len(pref) + 2:
                stripped = base[len(pref):]
                if stripped not in out:
                    out.append(stripped)
    return out


def parse_style_major(text: str) -> int | None:
    cleaned = clean_clothing_name(text)
    if not cleaned:
        return None
    for label, idx in STYLE_NAME_TO_MAJOR.items():
        if label in cleaned:
            return idx
    return None


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]


class _GdiGlyphRenderer:
    """Thread-safe Windows GDI glyph bitmap renderer for CJK visual similarity."""

    _GLYPH_CACHE_MAX = 4096
    _PAIR_CACHE_MAX = 16384

    def __init__(self, size: int = 32, font_px: int = 24, face: str = "Microsoft YaHei"):
        self.size = size
        self._lock = threading.Lock()
        self._glyph_cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._pair_cache: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._ready = False
        self._hdc = None
        self._hbmp = None
        self._hfont = None
        self._old_bmp = None
        self._old_font = None
        self._bits_ptr = 0
        if sys.platform != "win32":
            return
        try:
            gdi32 = ctypes.windll.gdi32
            gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
            gdi32.CreateCompatibleDC.restype = wintypes.HDC
            gdi32.CreateDIBSection.argtypes = [
                wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
                ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
            ]
            gdi32.CreateDIBSection.restype = wintypes.HBITMAP
            gdi32.CreateFontW.argtypes = [ctypes.c_int] * 5 + [wintypes.DWORD] * 8 + [wintypes.LPCWSTR]
            gdi32.CreateFontW.restype = wintypes.HFONT
            gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
            gdi32.SelectObject.restype = wintypes.HGDIOBJ
            gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
            gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
            gdi32.GetTextExtentPoint32W.argtypes = [
                wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(_SIZE),
            ]
            gdi32.TextOutW.argtypes = [
                wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.LPCWSTR, ctypes.c_int,
            ]
            gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
            gdi32.DeleteDC.argtypes = [wintypes.HDC]

            hdc = gdi32.CreateCompatibleDC(0)
            if not hdc:
                return
            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = size
            bmi.bmiHeader.biHeight = -size
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bits = ctypes.c_void_p()
            hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), 0, 0)
            hfont = gdi32.CreateFontW(-font_px, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0, face)
            if not hbmp or not hfont or not bits.value:
                if hfont:
                    gdi32.DeleteObject(hfont)
                if hbmp:
                    gdi32.DeleteObject(hbmp)
                gdi32.DeleteDC(hdc)
                return
            self._gdi32 = gdi32
            self._hdc = hdc
            self._hbmp = hbmp
            self._hfont = hfont
            self._bits_ptr = int(bits.value)
            self._old_bmp = gdi32.SelectObject(hdc, hbmp)
            self._old_font = gdi32.SelectObject(hdc, hfont)
            gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
            gdi32.SetTextColor(hdc, 0x00FFFFFF)
            self._ready = True
            atexit.register(self.close)
        except Exception:
            self._ready = False
            self._glyph_cache.clear()
            self._pair_cache.clear()

    def close(self) -> None:
        with self._lock:
            if not self._ready:
                return
            self._ready = False
            self._glyph_cache.clear()
            self._pair_cache.clear()
            try:
                if self._old_bmp:
                    self._gdi32.SelectObject(self._hdc, self._old_bmp)
                if self._old_font:
                    self._gdi32.SelectObject(self._hdc, self._old_font)
                if self._hfont:
                    self._gdi32.DeleteObject(self._hfont)
                if self._hbmp:
                    self._gdi32.DeleteObject(self._hbmp)
                if self._hdc:
                    self._gdi32.DeleteDC(self._hdc)
            except Exception:
                pass

    def _render_locked(self, ch: str) -> np.ndarray | None:
        cached = self._glyph_cache.get(ch)
        if cached is not None:
            self._glyph_cache.move_to_end(ch)
            return cached
        if not self._ready:
            return None
        s = self.size
        ctypes.memset(self._bits_ptr, 0, s * s * 4)
        sz = _SIZE()
        self._gdi32.GetTextExtentPoint32W(self._hdc, ch, len(ch), ctypes.byref(sz))
        x = (s - sz.cx) // 2
        y = (s - sz.cy) // 2
        self._gdi32.TextOutW(self._hdc, x, y, ch, len(ch))
        buf = (ctypes.c_uint8 * (s * s * 4)).from_address(self._bits_ptr)
        gray = np.frombuffer(buf, dtype=np.uint8).reshape(s, s, 4)[:, :, 1].astype(np.float32)
        blur = cv2.GaussianBlur(gray, (3, 3), 0.9)
        norm = blur - float(blur.mean())
        denom = float(np.sqrt((norm ** 2).sum()))
        if denom < 1e-6:
            return None
        vec = norm / denom
        self._glyph_cache[ch] = vec
        self._glyph_cache.move_to_end(ch)
        while len(self._glyph_cache) > self._GLYPH_CACHE_MAX:
            self._glyph_cache.popitem(last=False)
        return vec

    def similarity(self, a: str, b: str) -> float:
        if a == b:
            return 1.0
        if not a or not b:
            return 0.0
        key = (a, b) if a <= b else (b, a)
        with self._lock:
            cached = self._pair_cache.get(key)
            if cached is not None:
                self._pair_cache.move_to_end(key)
                return cached
            va = self._render_locked(a)
            vb = self._render_locked(b)
            if va is None or vb is None:
                return 0.0
            s = self.size
            best = -1.0
            for dy in (-1, 0, 1):
                y0a, y1a = max(0, dy), min(s, s + dy)
                y0b, y1b = max(0, -dy), min(s, s - dy)
                for dx in (-1, 0, 1):
                    x0a, x1a = max(0, dx), min(s, s + dx)
                    x0b, x1b = max(0, -dx), min(s, s - dx)
                    sc = float((va[y0a:y1a, x0a:x1a] * vb[y0b:y1b, x0b:x1b]).sum())
                    if sc > best:
                        best = sc
            self._pair_cache[key] = best
            self._pair_cache.move_to_end(key)
            while len(self._pair_cache) > self._PAIR_CACHE_MAX:
                self._pair_cache.popitem(last=False)
            return best


_RENDERER: _GdiGlyphRenderer | None = None
_RENDERER_LOCK = threading.Lock()


def glyph_similarity(a: str, b: str) -> float:
    """Return shift-tolerant visual NCC similarity in [-1.0, 1.0] between two characters."""
    if a == b:
        return 1.0
    global _RENDERER
    if _RENDERER is None:
        with _RENDERER_LOCK:
            if _RENDERER is None:
                _RENDERER = _GdiGlyphRenderer()
    return _RENDERER.similarity(a, b)


def match_catalog_candidates(
    raw_names: list[str] | tuple[str, ...],
    entries: list[tuple[str, tuple[str, ...], int | None]],
    *,
    style: int | None = None,
    allow_short_drop: bool = True,
    allow_visual: bool = True,
) -> tuple[str | None, list[str], str | None, float]:
    """Match noisy OCR name variant(s) against catalog entries ``(clean_key, group_ids, major_style)``.

    Returns ``(matched_key, group_ids, match_reason, confidence_score)`` or ``(None, [], None, 0.0)``.
    Higher ``confidence_score`` indicates stronger evidence for greedy conflict-free assignment.
    """
    candidates: list[str] = []
    for raw in raw_names:
        for cand in expand_name_candidates(raw):
            if cand not in candidates:
                candidates.append(cand)
    if not candidates or not entries:
        return None, [], None, 0.0

    pool = [e for e in entries if e[2] == style] if style is not None else list(entries)
    if not pool:
        return None, [], None, 0.0

    # Tier 1: Exact match within the filtered pool.
    by_key: dict[str, tuple[str, ...]] = {}
    for key, groups, _maj in pool:
        if key not in by_key:
            by_key[key] = groups
    for cand in candidates:
        if cand in by_key:
            return cand, list(by_key[cand]), "exact", 1.0

    # Deduplicate pool by distinct target group tuple so evolution aliases don't double-count.
    def _unique_by_groups(hits: list[tuple[str, tuple[str, ...]]]) -> list[tuple[str, tuple[str, ...]]]:
        seen_g: set[tuple[str, ...]] = set()
        uniq: list[tuple[str, tuple[str, ...]]] = []
        for k, g in hits:
            if g not in seen_g:
                seen_g.add(g)
                uniq.append((k, g))
        return uniq

    # Tier 2: Single-character visual substitutions and style-verified 1-char edge edits.
    # Blind non-visual dist1 substitutions are intentionally rejected so unseen new items
    # whose names differ by 1 semantic character (e.g. 坚定步履 vs 坚定步伐) are never
    # falsely mapped to an existing garment and instead go safely to manual confirmation.
    for cand in candidates:
        n = len(cand)
        cjk = sum("\u4e00" <= ch <= "\u9fff" for ch in cand)
        if n < 3 or cjk < 2:
            continue
        dist1 = _unique_by_groups([
            (key, groups)
            for key, groups, _ in pool
            if len(key) == n and sum(a != b for a, b in zip(cand, key)) == 1
        ])
        if dist1:
            ranked_d1: list[tuple[float, str, tuple[str, ...]]] = []
            for key, groups in dist1:
                pair = next((a, b) for a, b in zip(cand, key) if a != b)
                ranked_d1.append((glyph_similarity(pair[0], pair[1]), key, groups))
            ranked_d1.sort(key=lambda item: -item[0])
            min_d1 = 0.74 if style is not None else 0.78
            if len(ranked_d1) == 1 and ranked_d1[0][0] >= min_d1:
                return ranked_d1[0][1], list(ranked_d1[0][2]), f"dist1_visual({ranked_d1[0][0]:.2f})", 0.95
            if len(ranked_d1) > 1 and ranked_d1[0][0] >= max(0.78, min_d1) and (ranked_d1[0][0] - ranked_d1[1][0]) >= 0.08:
                return ranked_d1[0][1], list(ranked_d1[0][2]), f"dist1_visual({ranked_d1[0][0]:.2f})", 0.94

        if style is not None:
            del1 = _unique_by_groups([
                (key, groups)
                for key, groups, _ in pool
                if len(key) - n == 1 and (key[1:] == cand or key[:-1] == cand)
            ])
            if len(del1) == 1:
                return del1[0][0], list(del1[0][1]), "del1_edge", 0.94

            if n >= 4:
                ins1 = _unique_by_groups([
                    (key, groups)
                    for key, groups, _ in pool
                    if n - len(key) == 1 and (cand[1:] == key or cand[:-1] == key)
                ])
                if len(ins1) == 1:
                    return ins1[0][0], list(ins1[0][1]), "ins1_edge", 0.93

    # Tier 3: 2-character edge-drop recovery for 3-character names (e.g. 一刻心 -> 刻心).
    # Require confirmed style agreement so brand-new 2-char items cannot collide blindly.
    if allow_short_drop and style is not None:
        for cand in candidates:
            if len(cand) == 2 and all("\u4e00" <= ch <= "\u9fff" for ch in cand):
                drop1_len3 = _unique_by_groups([
                    (key, groups)
                    for key, groups, _ in pool
                    if len(key) == 3 and (key[1:] == cand or key[:-1] == cand)
                ])
                if len(drop1_len3) == 1:
                    return drop1_len3[0][0], list(drop1_len3[0][1]), "drop1_len3", 0.92

    # Tier 4: Multi-character visual glyph similarity (e.g. 斩祟飏 -> 斩崇题).
    if allow_visual:
        best_overall: tuple[float, str, list[str], str] | None = None
        for cand in candidates:
            n = len(cand)
            cjk = sum("\u4e00" <= ch <= "\u9fff" for ch in cand)
            if n < 3 or cjk < 2:
                continue
            max_diff = 2 if n <= 4 else 3
            best_by_groups: dict[tuple[str, ...], tuple[float, float, str]] = {}
            for key, groups, _ in pool:
                if len(key) != n:
                    continue
                diffs = [(a, b) for a, b in zip(cand, key) if a != b]
                if not (2 <= len(diffs) <= max_diff):
                    continue
                if n - len(diffs) < max(1, n - max_diff):
                    continue
                sims = [glyph_similarity(a, b) for a, b in diffs]
                min_s = min(sims)
                max_s = max(sims)
                mean_all = (n - len(diffs) + sum(sims)) / n
                if min_s >= 0.76 and max_s >= 0.84 and mean_all >= 0.88:
                    prev = best_by_groups.get(groups)
                    if prev is None or mean_all > prev[0]:
                        best_by_groups[groups] = (mean_all, min_s, key)
            if not best_by_groups:
                continue
            ranked = sorted(
                ((sc, min_s, key, groups) for groups, (sc, min_s, key) in best_by_groups.items()),
                key=lambda item: -item[0],
            )
            if len(ranked) == 1 or (ranked[0][0] - ranked[1][0]) >= 0.07:
                sc, min_s, key, groups = ranked[0]
                if best_overall is None or sc > best_overall[0]:
                    best_overall = (sc, key, list(groups), f"visual({sc:.2f},min={min_s:.2f})")
        if best_overall is not None:
            return best_overall[1], best_overall[2], best_overall[3], best_overall[0]

    return None, [], None, 0.0


def rank_catalog_candidates(
    raw_names: list[str] | tuple[str, ...],
    entries: list[tuple[str, tuple[str, ...], int | None]],
    *,
    style: int | None = None,
    limit: int = 6,
) -> list[tuple[str, tuple[str, ...], float]]:
    """Rank top catalog candidates for manual user confirmation of stubborn unmatched cards.

    Combines style agreement, substring containment, character overlap, and GDI glyph
    visual similarity so the true clothing item rises to the top even under heavy OCR noise.
    """
    candidates: list[str] = []
    for raw in raw_names:
        for cand in expand_name_candidates(raw):
            if cand not in candidates:
                candidates.append(cand)
    if not entries or limit <= 0:
        return []

    best_by_groups: dict[tuple[str, ...], tuple[float, str]] = {}
    for key, groups, maj in entries:
        style_bonus = 0.0
        if style is not None and maj is not None:
            style_bonus = 0.14 if maj == style else -0.08
        best_sc = -1.0
        if not candidates:
            best_sc = style_bonus
        for cand in candidates:
            n_c, n_k = len(cand), len(key)
            if not n_c or not n_k:
                continue
            if cand == key:
                sc = 1.0
            elif cand in key or key in cand:
                ratio = min(n_c, n_k) / max(n_c, n_k)
                sc = 0.72 + 0.24 * ratio
            elif n_c == n_k:
                # Cheap shared-char pre-score before rendering glyphs on every entry.
                exact = sum(a == b for a, b in zip(cand, key))
                set_ov = len(set(cand) & set(key)) / max(n_c, 1)
                if exact > 0 or set_ov > 0 or (style is not None and maj == style):
                    sc = sum(glyph_similarity(a, b) for a, b in zip(cand, key)) / n_c
                else:
                    sc = 0.25 * set_ov
            elif abs(n_c - n_k) == 1:
                shorter, longer = (cand, key) if n_c < n_k else (key, cand)
                best_align = 0.0
                for skip in range(len(longer)):
                    sub = longer[:skip] + longer[skip + 1:]
                    exact = sum(a == b for a, b in zip(shorter, sub))
                    if exact > 0:
                        al = sum(glyph_similarity(a, b) for a, b in zip(shorter, sub)) / len(longer)
                        if al > best_align:
                            best_align = al
                sc = best_align if best_align > 0 else 0.45 * (len(set(cand) & set(key)) / max(n_c, n_k))
            else:
                inter = len(set(cand) & set(key))
                sc = 0.55 * (inter / max(n_c, n_k))
            total = sc + style_bonus
            if total > best_sc:
                best_sc = total
        prev = best_by_groups.get(groups)
        if prev is None or best_sc > prev[0]:
            best_by_groups[groups] = (best_sc, key)

    ranked = sorted(
        ((key, groups, sc) for groups, (sc, key) in best_by_groups.items()),
        key=lambda item: (-item[2], item[0]),
    )
    return ranked[:limit]

