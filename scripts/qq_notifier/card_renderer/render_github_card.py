"""Render crisp, mobile-friendly PNG notification cards for GitHub dev-group events.

Supports automatic Beijing sunset-to-sunrise Dark Mode and Microsoft YaHei typography.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import io
import math
import os
from pathlib import Path
import re
from typing import Any

from PIL import Image, ImageDraw, ImageFont

CARD_WIDTH = 1040
OUTER_PAD = 28
INNER_X = OUTER_PAD
INNER_W = CARD_WIDTH - OUTER_PAD * 2
CONTENT_PAD_X = 40
CONTENT_W = INNER_W - CONTENT_PAD_X * 2
MAX_CARD_HEIGHT = 2200

BJ_TZ = timezone(timedelta(hours=8))
# Beijing reference coordinates for China sunset/sunrise auto dark mode.
BEIJING_LAT = 39.9042
BEIJING_LON = 116.4074

PALETTES: dict[str, dict[str, Any]] = {
    "light": {
        "canvas_bg": (242, 246, 250),
        "card_bg": (255, 255, 255),
        "card_border": (224, 232, 240),
        "card_shadow": (15, 23, 42, 20),
        "ink_primary": (15, 23, 42),
        "ink_secondary": (51, 65, 85),
        "ink_muted": (100, 116, 139),
        "ink_light": (148, 163, 184),
        "divider": (229, 235, 242),
        "surface_soft": (248, 250, 252),
        "surface_code": (244, 247, 251),
        "surface_code_head": (236, 241, 247),
        "border_soft": (226, 232, 240),
        "branch_bg": (241, 245, 249),
        "branch_ink": (51, 65, 85),
        "branch_border": (203, 213, 225),
        "quote_bar": (148, 163, 184),
        "check_on_bg": (22, 163, 74),
        "check_on_mark": (255, 255, 255),
        "check_off_border": (148, 163, 184),
        "stat_add": (22, 163, 74),
        "stat_del": (220, 38, 38),
        "diff_add_bg": (220, 252, 231),
        "diff_add_ink": (21, 128, 61),
        "diff_del_bg": (254, 226, 226),
        "diff_del_ink": (185, 28, 28),
        "diff_hunk_bg": (224, 242, 254),
        "diff_hunk_ink": (3, 105, 161),
        "img_pill_bg": (239, 246, 255),
        "img_pill_ink": (29, 78, 216),
        "img_pill_border": (191, 219, 254),
        "tones": {
            "green": {"bar": (22, 163, 74), "pill_bg": (220, 252, 231), "pill_ink": (21, 128, 61)},
            "purple": {"bar": (124, 58, 237), "pill_bg": (243, 232, 255), "pill_ink": (109, 40, 217)},
            "red": {"bar": (220, 38, 38), "pill_bg": (254, 226, 226), "pill_ink": (185, 28, 28)},
            "blue": {"bar": (37, 99, 235), "pill_bg": (219, 234, 254), "pill_ink": (29, 78, 216)},
            "amber": {"bar": (217, 119, 6), "pill_bg": (254, 243, 199), "pill_ink": (180, 83, 9)},
            "teal": {"bar": (13, 148, 136), "pill_bg": (204, 251, 241), "pill_ink": (15, 118, 110)},
            "slate": {"bar": (71, 85, 105), "pill_bg": (241, 245, 249), "pill_ink": (51, 65, 85)},
        },
    },
    "dark": {
        "canvas_bg": (11, 15, 23),
        "card_bg": (22, 27, 36),
        "card_border": (45, 54, 68),
        "card_shadow": (0, 0, 0, 90),
        "ink_primary": (241, 245, 249),
        "ink_secondary": (212, 220, 230),
        "ink_muted": (148, 163, 184),
        "ink_light": (108, 122, 142),
        "divider": (42, 51, 64),
        "surface_soft": (30, 37, 49),
        "surface_code": (14, 18, 26),
        "surface_code_head": (30, 37, 49),
        "border_soft": (48, 58, 74),
        "branch_bg": (32, 40, 54),
        "branch_ink": (203, 213, 225),
        "branch_border": (56, 68, 86),
        "quote_bar": (92, 108, 132),
        "check_on_bg": (34, 197, 94),
        "check_on_mark": (11, 15, 23),
        "check_off_border": (100, 116, 139),
        "stat_add": (74, 222, 128),
        "stat_del": (248, 113, 113),
        "diff_add_bg": (19, 53, 35),
        "diff_add_ink": (110, 231, 152),
        "diff_del_bg": (64, 24, 30),
        "diff_del_ink": (252, 148, 148),
        "diff_hunk_bg": (22, 46, 74),
        "diff_hunk_ink": (125, 211, 252),
        "img_pill_bg": (23, 44, 74),
        "img_pill_ink": (147, 197, 253),
        "img_pill_border": (44, 78, 124),
        "tones": {
            "green": {"bar": (34, 197, 94), "pill_bg": (20, 56, 36), "pill_ink": (110, 231, 152)},
            "purple": {"bar": (167, 139, 250), "pill_bg": (46, 30, 76), "pill_ink": (216, 180, 254)},
            "red": {"bar": (248, 113, 113), "pill_bg": (68, 26, 32), "pill_ink": (252, 165, 165)},
            "blue": {"bar": (96, 165, 250), "pill_bg": (22, 46, 82), "pill_ink": (147, 197, 253)},
            "amber": {"bar": (251, 191, 36), "pill_bg": (66, 46, 18), "pill_ink": (253, 224, 71)},
            "teal": {"bar": (45, 212, 191), "pill_bg": (16, 56, 56), "pill_ink": (94, 234, 212)},
            "slate": {"bar": (148, 163, 184), "pill_bg": (38, 46, 60), "pill_ink": (203, 213, 225)},
        },
    },
}

NO_LINE_START = set("，。、；：！？）》】」』”’.,;:!?)]}%")

EMOJI_REPLACEMENTS: list[tuple[str, str]] = [
    ("✨", "[新]"),
    ("🚀", "[优]"),
    ("🐛", "[修]"),
    ("📚", "[文]"),
    ("✅", "✓"),
    ("☑️", "✓"),
    ("✔", "✓"),
    ("❌", "✗"),
    ("✖", "✗"),
    ("⚠️", "[!]"),
    ("⚠", "[!]"),
    ("🔥", "[热]"),
    ("💡", "[注]"),
    ("🎉", ""),
    ("👍", "+1"),
    ("👎", "-1"),
    ("👀", ""),
    ("❤", ""),
    ("🔧", ""),
    ("🔨", ""),
    ("📦", ""),
    ("📝", ""),
    ("🎨", ""),
    ("⚡", ""),
    ("🔒", ""),
    ("📌", ""),
    ("🔗", ""),
    ("📸", "[图]"),
    ("🖼️", "[图]"),
    ("🖼", "[图]"),
    ("🎣", ""),
    ("📢", ""),
]

_ASTRAL_RE = re.compile(r"[\U00010000-\U0010FFFF\uFE0E\uFE0F\u200D]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")


def beijing_sun_hours(day_of_year: int) -> tuple[float, float]:
    """Compute approximate local Beijing (UTC+8) sunrise & sunset hours using NOAA solar equations."""
    gamma = 2.0 * math.pi / 365.0 * (day_of_year - 1)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )
    lat_rad = math.radians(BEIJING_LAT)
    zenith_rad = math.radians(90.833)
    cos_ha = (math.cos(zenith_rad) / (math.cos(lat_rad) * math.cos(decl))) - math.tan(lat_rad) * math.tan(decl)
    cos_ha = max(-1.0, min(1.0, cos_ha))
    ha_deg = math.degrees(math.acos(cos_ha))

    sunrise_min = 720.0 - 4.0 * (BEIJING_LON + ha_deg) - eqtime + 8.0 * 60.0
    sunset_min = 720.0 - 4.0 * (BEIJING_LON - ha_deg) - eqtime + 8.0 * 60.0
    return sunrise_min / 60.0, sunset_min / 60.0


def is_beijing_night(now_bj: datetime | None = None) -> bool:
    dt = now_bj.astimezone(BJ_TZ) if now_bj is not None else datetime.now(BJ_TZ)
    doy = dt.timetuple().tm_yday
    sunrise_h, sunset_h = beijing_sun_hours(doy)
    cur_h = dt.hour + dt.minute / 60.0 + dt.second / 3600.0
    return cur_h < sunrise_h or cur_h >= sunset_h


def resolve_theme(spec: dict[str, Any]) -> str:
    explicit = str(spec.get("theme") or os.environ.get("CARD_THEME", "auto")).strip().lower()
    if explicit in ("dark", "light"):
        return explicit
    return "dark" if is_beijing_night() else "light"


def sanitize_text(value: Any) -> str:
    text = str(value or "")
    text = _CONTROL_RE.sub("", text)
    for src, dst in EMOJI_REPLACEMENTS:
        if src in text:
            text = text.replace(src, dst)
    text = _ASTRAL_RE.sub("", text)
    return text.replace("\t", "  ")


def _find_font_file(candidates: list[Path]) -> Path | None:
    for path in candidates:
        if path.is_file():
            return path
    return None


@lru_cache(maxsize=4)
def _resolve_font_paths() -> tuple[Path | None, Path | None, Path | None]:
    here = Path(__file__).resolve().parent
    env_font_dir = Path(os.environ.get("CARD_FONT_DIR", "/opt/qq-card-renderer/fonts"))
    # Prefer Microsoft YaHei (GB-standard Simplified Chinese UI shapes, crisp screen hinting) over VF fallback.
    sans_regular = _find_font_file([
        env_font_dir / "msyh.ttc",
        here / "fonts" / "msyh.ttc",
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        env_font_dir / "NotoSansSC-Regular.otf",
        env_font_dir / "NotoSansSC-VF.ttf",
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
        Path("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ])
    sans_bold = _find_font_file([
        env_font_dir / "msyhbd.ttc",
        here / "fonts" / "msyhbd.ttc",
        Path(r"C:\Windows\Fonts\msyhbd.ttc"),
        env_font_dir / "NotoSansSC-Bold.otf",
    ]) or sans_regular
    mono = _find_font_file([
        env_font_dir / "CascadiaMono.ttf",
        here / "fonts" / "CascadiaMono.ttf",
        Path(r"C:\Windows\Fonts\CascadiaMono.ttf"),
        Path(r"C:\Windows\Fonts\consola.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf"),
    ])
    return sans_regular, sans_bold, mono


@lru_cache(maxsize=64)
def get_font(kind: str, size: int, weight: int = 400) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    sans_regular, sans_bold, mono = _resolve_font_paths()
    if kind == "mono" and mono is not None:
        try:
            f = ImageFont.truetype(str(mono), size)
            try:
                axes = f.get_variation_axes()
                if axes:
                    f.set_variation_by_axes([max(axes[0]["minimum"], min(axes[0]["maximum"], weight))])
            except Exception:
                pass
            return f
        except Exception:
            pass

    target = sans_bold if weight >= 600 else sans_regular
    if target is not None:
        try:
            f = ImageFont.truetype(str(target), size)
            if target.name.lower().endswith("-vf.ttf"):
                try:
                    f.set_variation_by_axes([weight])
                except Exception:
                    pass
            return f
        except Exception:
            pass

    return ImageFont.load_default()


def _pick_mono_or_sans(text: str, mono_font: ImageFont.ImageFont, sans_font: ImageFont.ImageFont) -> ImageFont.ImageFont:
    """Use monospace for ASCII code/SHAs and gracefully switch to CJK sans when text contains non-ASCII chars."""
    return mono_font if text.isascii() else sans_font


def _text_width(font: ImageFont.ImageFont, text: str) -> float:
    if not text:
        return 0.0
    try:
        return float(font.getlength(text))
    except Exception:
        bbox = font.getbbox(text)
        return float(bbox[2] - bbox[0])


def _draw_text_y(draw: ImageDraw.ImageDraw, x: float, y: float, text: str, font: ImageFont.ImageFont, fill: tuple[int, int, int]) -> None:
    if not text:
        return
    draw.text((x, y), text, font=font, fill=fill)


def wrap_text(text: str, font: ImageFont.ImageFont, max_width: float, max_lines: int = 20) -> tuple[list[str], bool]:
    """Wrap CJK + Latin text cleanly without orphan leading punctuation."""
    clean = sanitize_text(text).strip()
    if not clean:
        return [], False
    lines: list[str] = []
    truncated = False
    for raw_para in clean.splitlines():
        para = raw_para.strip()
        if not para:
            continue
        cur = ""
        i = 0
        n = len(para)
        while i < n:
            ch = para[i]
            if ch.isascii() and (ch.isalnum() or ch in "_-/#@."):
                j = i + 1
                while j < n and para[j].isascii() and (para[j].isalnum() or para[j] in "_-/#@."):
                    j += 1
                token = para[i:j]
                if _text_width(font, token) > max_width:
                    token = ch
                    j = i + 1
            else:
                token = ch
                j = i + 1

            candidate = cur + token
            if not cur and len(token) == 1 and token in NO_LINE_START and lines:
                lines[-1] += token
                i = j
                continue
            if cur and _text_width(font, candidate) > max_width:
                if len(token) == 1 and token in NO_LINE_START and _text_width(font, candidate) <= max_width + 32:
                    lines.append(candidate)
                    cur = ""
                    i = j
                else:
                    lines.append(cur.rstrip())
                    cur = token.lstrip()
                    i = j
                if len(lines) >= max_lines:
                    truncated = True
                    break
            else:
                cur = candidate
                i = j

        if truncated:
            break
        if cur.strip():
            lines.append(cur.rstrip())
            if len(lines) >= max_lines:
                truncated = False
                break

    if truncated and lines:
        last = lines[-1].rstrip("，。、；： ,.;:-")
        while last and _text_width(font, last + "…") > max_width:
            last = last[:-1]
        lines[-1] = (last + "…") if last else "…"
    return lines, truncated


def truncate_single_line(text: str, font: ImageFont.ImageFont, max_width: float) -> str:
    clean = sanitize_text(text).replace("\n", " ").strip()
    if not clean:
        return ""
    if _text_width(font, clean) <= max_width:
        return clean
    lo, hi = 0, len(clean)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _text_width(font, clean[:mid] + "…") <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return clean[:lo].rstrip() + "…" if lo > 0 else "…"


def _parse_hex_color(hex_str: str) -> tuple[int, int, int] | None:
    s = str(hex_str or "").strip().lstrip("#")
    if len(s) != 6:
        return None
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return None


def _label_colors(hex_str: str, is_dark: bool) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    """Convert a GitHub label hex color into refined soft pill bg, border, and high-contrast ink."""
    rgb = _parse_hex_color(hex_str)
    if not rgb:
        if is_dark:
            return (36, 44, 58), (64, 76, 96), (203, 213, 225)
        return (241, 245, 249), (203, 213, 225), (51, 65, 85)
    r, g, b = rgb
    if is_dark:
        bg = (int(r * 0.22 + 22 * 0.78), int(g * 0.22 + 27 * 0.78), int(b * 0.22 + 36 * 0.78))
        border = (int(r * 0.45 + 36 * 0.55), int(g * 0.45 + 44 * 0.55), int(b * 0.45 + 58 * 0.55))
        # Lift dark colors toward bright pastel ink on dark background.
        ink = (int(r * 0.55 + 255 * 0.45), int(g * 0.55 + 255 * 0.45), int(b * 0.55 + 255 * 0.45))
        return bg, border, ink

    bg = (int(r * 0.16 + 255 * 0.84), int(g * 0.16 + 255 * 0.84), int(b * 0.16 + 255 * 0.84))
    border = (int(r * 0.36 + 255 * 0.64), int(g * 0.36 + 255 * 0.64), int(b * 0.36 + 255 * 0.64))
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    factor = 0.45 if lum > 175 else (0.62 if lum > 125 else 0.85)
    ink = (max(15, int(r * factor)), max(15, int(g * factor)), max(25, int(b * factor)))
    return bg, border, ink


def _draw_pill(
    draw: ImageDraw.ImageDraw | None,
    x: float,
    y: float,
    text: str,
    font: ImageFont.ImageFont,
    bg: tuple[int, int, int],
    ink: tuple[int, int, int],
    border: tuple[int, int, int] | None = None,
    pad_x: int = 14,
    height: int = 34,
    radius: int = 10,
    dot_color: tuple[int, int, int] | None = None,
) -> float:
    clean = sanitize_text(text).strip()
    dot_space = 16 if dot_color else 0
    tw = _text_width(font, clean)
    w = tw + pad_x * 2 + dot_space
    safe_radius = min(radius, max(2, int(height // 2)))
    if draw is not None:
        draw.rounded_rectangle(
            [x, y, x + w, y + height],
            radius=safe_radius,
            fill=bg,
            outline=border,
            width=1 if border else 0,
        )
        tx = x + pad_x
        if dot_color:
            cy = y + height / 2
            draw.ellipse([tx, cy - 4.5, tx + 9, cy + 4.5], fill=dot_color)
            tx += dot_space
        bbox = font.getbbox(clean or "A")
        th = bbox[3] - bbox[1]
        ty = y + (height - th) / 2 - bbox[1]
        draw.text((tx, ty), clean, font=font, fill=ink)
    return w


def _render_card_pass(spec: dict[str, Any], draw: ImageDraw.ImageDraw | None, theme: str) -> int:
    """Two-pass layout engine: pass 1 (draw=None) computes total height, pass 2 draws."""
    pal = PALETTES[theme]
    is_dark = theme == "dark"
    tone_name = str(spec.get("tone") or "blue").lower()
    tone = pal["tones"].get(tone_name, pal["tones"]["blue"])

    f_badge = get_font("sans", 21, 700)
    f_repo = get_font("mono", 20, 600)
    f_time = get_font("mono", 19, 400)
    f_title = get_font("sans", 34, 700)
    f_action = get_font("sans", 22, 600)
    f_meta = get_font("sans", 20, 600)
    f_meta_mono = get_font("mono", 19, 600)
    f_parent = get_font("sans", 21, 600)
    f_heading = get_font("sans", 24, 700)
    f_body = get_font("sans", 23, 400)
    f_quote = get_font("sans", 21, 400)
    f_code = get_font("mono", 19, 400)
    f_code_cjk = get_font("sans", 19, 400)
    f_diff = get_font("mono", 18, 400)
    f_diff_cjk = get_font("sans", 18, 400)
    f_commit_msg = get_font("sans", 22, 500)
    f_commit_author = get_font("sans", 19, 400)
    f_footer = get_font("mono", 18, 400)
    f_brand = get_font("sans", 19, 600)

    x0 = INNER_X + CONTENT_PAD_X
    x_right = INNER_X + INNER_W - CONTENT_PAD_X
    y = OUTER_PAD + 34

    # ---- 1. Top Header Row
    badge_text = sanitize_text(spec.get("badge") or "GitHub").strip()
    repo_text = sanitize_text(spec.get("repo") or spec.get("project") or "GitHub").strip()
    ts_text = sanitize_text(spec.get("timestamp") or "").strip()

    bw = _draw_pill(
        draw,
        x0,
        y,
        badge_text,
        f_badge,
        bg=tone["pill_bg"],
        ink=tone["pill_ink"],
        pad_x=16,
        height=38,
        radius=12,
        dot_color=tone["bar"],
    )

    ts_w = _text_width(f_time, ts_text) if ts_text else 0
    repo_max_w = max(120, CONTENT_W - bw - 18 - (ts_w + 18 if ts_w else 0))
    repo_font = _pick_mono_or_sans(repo_text, f_repo, f_meta)
    repo_fit = truncate_single_line(repo_text, repo_font, repo_max_w)
    if draw is not None:
        rb = repo_font.getbbox(repo_fit or "A")
        ry = y + (38 - (rb[3] - rb[1])) / 2 - rb[1]
        draw.text((x0 + bw + 14, ry), repo_fit, font=repo_font, fill=pal["ink_muted"])
        if ts_text:
            tb = f_time.getbbox(ts_text)
            ty = y + (38 - (tb[3] - tb[1])) / 2 - tb[1]
            draw.text((x_right - ts_w, ty), ts_text, font=f_time, fill=pal["ink_light"])
    y += 54

    # ---- 2. Parent Context Strip
    parent = spec.get("parent")
    if isinstance(parent, dict) and parent.get("title"):
        p_badge = sanitize_text(parent.get("badge") or "").strip()
        p_tone = pal["tones"].get(str(parent.get("tone") or "slate").lower(), pal["tones"]["slate"])
        p_title_raw = sanitize_text(parent.get("title") or "").strip()
        box_h = 52
        if draw is not None:
            draw.rounded_rectangle(
                [x0, y, x_right, y + box_h],
                radius=12,
                fill=pal["surface_soft"],
                outline=pal["border_soft"],
                width=1,
            )
            draw.rounded_rectangle([x0, y + 8, x0 + 4, y + box_h - 8], radius=2, fill=p_tone["bar"])
        px = x0 + 16
        if p_badge:
            pbw = _draw_pill(
                draw,
                px,
                y + 10,
                p_badge,
                f_meta,
                bg=p_tone["pill_bg"],
                ink=p_tone["pill_ink"],
                pad_x=11,
                height=32,
                radius=8,
            )
            px += pbw + 12
        p_title = truncate_single_line(p_title_raw, f_parent, max(120, x_right - 16 - px))
        if draw is not None:
            pb = f_parent.getbbox(p_title or "A")
            py = y + (box_h - (pb[3] - pb[1])) / 2 - pb[1]
            draw.text((px, py), p_title, font=f_parent, fill=pal["ink_primary"])
        y += box_h + 18

    # ---- 3. Main Title
    title_text = sanitize_text(spec.get("title") or "").strip()
    if title_text:
        title_lines, _ = wrap_text(title_text, f_title, CONTENT_W, max_lines=3)
        line_h = 46
        for line in title_lines:
            if draw is not None:
                _draw_text_y(draw, x0, y, line, f_title, pal["ink_primary"])
            y += line_h
        y += 8

    # ---- 4. Metadata Row
    action_label = sanitize_text(spec.get("actionLabel") or "").strip()
    actor = sanitize_text(spec.get("actor") or "").strip()
    actor_role = sanitize_text(spec.get("actorRole") or "").strip()
    branch = spec.get("branch") if isinstance(spec.get("branch"), dict) else None
    stats = spec.get("stats") if isinstance(spec.get("stats"), dict) else None

    if action_label or actor or branch or stats:
        cx = x0
        row_h = 34
        gap = 10

        def ensure_fit(need_w: float) -> None:
            nonlocal cx, y
            if cx > x0 and cx + need_w > x_right:
                cx = x0
                y += row_h + 10

        if action_label:
            al_fit = truncate_single_line(action_label, f_action, CONTENT_W)
            aw = _text_width(f_action, al_fit)
            if draw is not None:
                ab = f_action.getbbox(al_fit or "A")
                ay = y + (row_h - (ab[3] - ab[1])) / 2 - ab[1]
                draw.text((cx, ay), al_fit, font=f_action, fill=pal["ink_secondary"])
            cx += aw + 12
        elif actor:
            pill_w = _draw_pill(None, 0, 0, f"@{actor}", f_meta, pal["surface_soft"], pal["ink_primary"], pal["border_soft"], pad_x=12, height=row_h)
            ensure_fit(pill_w)
            _draw_pill(draw, cx, y, f"@{actor}", f_meta, pal["surface_soft"], pal["ink_primary"], pal["border_soft"], pad_x=12, height=row_h)
            cx += pill_w + gap

        if actor_role:
            rw = _draw_pill(None, 0, 0, actor_role, f_meta, tone["pill_bg"], tone["pill_ink"], pad_x=10, height=30, radius=8)
            ensure_fit(rw)
            _draw_pill(draw, cx, y + 2, actor_role, f_meta, tone["pill_bg"], tone["pill_ink"], pad_x=10, height=30, radius=8)
            cx += rw + gap

        if branch and (branch.get("head") or branch.get("base")):
            head = sanitize_text(branch.get("head") or "").strip()
            base = sanitize_text(branch.get("base") or "").strip()
            b_text = f"{head} -> {base}" if head and base else (head or base)
            b_font = _pick_mono_or_sans(b_text, f_meta_mono, f_meta)
            b_text = truncate_single_line(b_text, b_font, CONTENT_W * 0.65)
            brw = _draw_pill(None, 0, 0, b_text, b_font, pal["branch_bg"], pal["branch_ink"], pal["branch_border"], pad_x=12, height=32, radius=9)
            ensure_fit(brw)
            _draw_pill(draw, cx, y + 1, b_text, b_font, pal["branch_bg"], pal["branch_ink"], pal["branch_border"], pad_x=12, height=32, radius=9)
            cx += brw + gap

        if stats:
            add = stats.get("additions")
            dele = stats.get("deletions")
            files = stats.get("changedFiles")
            commits_n = stats.get("commits")
            if isinstance(add, int) and isinstance(dele, int):
                add_t = f"+{add}"
                del_t = f"-{dele}"
                extra_parts = []
                if isinstance(files, int) and files > 0:
                    extra_parts.append(f"{files} 文件")
                if isinstance(commits_n, int) and commits_n > 0:
                    extra_parts.append(f"{commits_n} 提交")
                extra_t = " · " + " · ".join(extra_parts) if extra_parts else ""
                sw = _text_width(f_meta_mono, add_t) + 10 + _text_width(f_meta_mono, del_t) + (_text_width(f_meta, extra_t) if extra_t else 0) + 24
                ensure_fit(sw)
                if draw is not None:
                    draw.rounded_rectangle([cx, y + 1, cx + sw, y + 33], radius=9, fill=pal["surface_soft"], outline=pal["border_soft"], width=1)
                    tx = cx + 12
                    ab = f_meta_mono.getbbox(add_t)
                    ty_m = y + 1 + (32 - (ab[3] - ab[1])) / 2 - ab[1]
                    draw.text((tx, ty_m), add_t, font=f_meta_mono, fill=pal["stat_add"])
                    tx += _text_width(f_meta_mono, add_t) + 10
                    draw.text((tx, ty_m), del_t, font=f_meta_mono, fill=pal["stat_del"])
                    tx += _text_width(f_meta_mono, del_t)
                    if extra_t:
                        eb = f_meta.getbbox(extra_t)
                        ty_e = y + 1 + (32 - (eb[3] - eb[1])) / 2 - eb[1]
                        draw.text((tx, ty_e), extra_t, font=f_meta, fill=pal["ink_muted"])
                cx += sw + gap

        y += row_h + 14

    # ---- 5. Labels row
    labels = spec.get("labels")
    if isinstance(labels, list) and labels:
        lx = x0
        l_row_h = 30
        shown_labels = 0
        for lb in labels[:8]:
            if not isinstance(lb, dict):
                continue
            name = sanitize_text(lb.get("name") or "").strip()
            if not name:
                continue
            name = truncate_single_line(name, f_meta, 240)
            lbg, lbd, link = _label_colors(str(lb.get("color") or ""), is_dark)
            lw = _draw_pill(None, 0, 0, name, f_meta, lbg, link, lbd, pad_x=12, height=l_row_h, radius=999)
            if lx > x0 and lx + lw > x_right:
                lx = x0
                y += l_row_h + 8
            _draw_pill(draw, lx, y, name, f_meta, lbg, link, lbd, pad_x=12, height=l_row_h, radius=999)
            lx += lw + 8
            shown_labels += 1
        if shown_labels:
            y += l_row_h + 14

    # ---- 6. Inline Code Review File Path + Diff Hunk
    file_ref = spec.get("fileRef") if isinstance(spec.get("fileRef"), dict) else None
    diff_lines = spec.get("diffLines") if isinstance(spec.get("diffLines"), list) else []
    if file_ref and file_ref.get("path"):
        path_str = sanitize_text(file_ref.get("path") or "").strip()
        line_no = file_ref.get("line")
        ref_label = f"{path_str} : L{line_no}" if line_no else path_str
        ref_font = _pick_mono_or_sans(ref_label, f_meta_mono, f_meta)
        ref_label = truncate_single_line(ref_label, ref_font, CONTENT_W - 28)
        header_h = 38
        code_lines = [d for d in diff_lines[:6] if isinstance(d, dict) and d.get("text") is not None]
        diff_line_h = 28
        box_h = header_h + (len(code_lines) * diff_line_h + 16 if code_lines else 0)
        if draw is not None:
            draw.rounded_rectangle([x0, y, x_right, y + box_h], radius=12, fill=pal["surface_code"], outline=pal["border_soft"], width=1)
            draw.rounded_rectangle([x0, y, x_right, y + header_h], radius=12, fill=pal["surface_code_head"])
            if code_lines:
                draw.rectangle([x0 + 1, y + header_h - 10, x_right - 1, y + header_h], fill=pal["surface_code_head"])
                draw.line([x0, y + header_h, x_right, y + header_h], fill=pal["border_soft"], width=1)
            fb = ref_font.getbbox(ref_label or "A")
            fy = y + (header_h - (fb[3] - fb[1])) / 2 - fb[1]
            draw.text((x0 + 14, fy), ref_label, font=ref_font, fill=pal["ink_primary"])
            cy = y + header_h + 8
            for dl in code_lines:
                dtype = str(dl.get("type") or "ctx")
                raw_dtext = sanitize_text(str(dl.get("text") or ""))
                dfont = _pick_mono_or_sans(raw_dtext, f_diff, f_diff_cjk)
                dtext = truncate_single_line(raw_dtext, dfont, CONTENT_W - 28)
                if dtype == "add":
                    draw.rectangle([x0 + 2, cy, x_right - 2, cy + diff_line_h], fill=pal["diff_add_bg"])
                    dcolor = pal["diff_add_ink"]
                elif dtype == "del":
                    draw.rectangle([x0 + 2, cy, x_right - 2, cy + diff_line_h], fill=pal["diff_del_bg"])
                    dcolor = pal["diff_del_ink"]
                elif dtype == "hunk":
                    draw.rectangle([x0 + 2, cy, x_right - 2, cy + diff_line_h], fill=pal["diff_hunk_bg"])
                    dcolor = pal["diff_hunk_ink"]
                else:
                    dcolor = pal["ink_secondary"]
                db = dfont.getbbox(dtext or "A")
                dy = cy + (diff_line_h - (db[3] - db[1])) / 2 - db[1]
                draw.text((x0 + 14, dy), dtext, font=dfont, fill=dcolor)
                cy += diff_line_h
        y += box_h + 18

    # ---- Divider before main body / commits
    blocks = spec.get("blocks") if isinstance(spec.get("blocks"), list) else []
    commits = spec.get("commits") if isinstance(spec.get("commits"), list) else []
    if blocks or commits:
        if draw is not None:
            draw.line([x0, y, x_right, y], fill=pal["divider"], width=1)
        y += 22

    # ---- 7. Structured Markdown Body Blocks
    used_lines = 0
    max_body_lines = int(spec.get("maxBodyLines") or 20)
    was_truncated = bool(spec.get("truncated"))
    has_non_quote_blocks = any(
        isinstance(b, dict) and str(b.get("type") or "paragraph") != "quote" and sanitize_text(b.get("text") or "").strip()
        for b in blocks
    )

    for blk in blocks:
        if used_lines >= max_body_lines:
            was_truncated = True
            break
        if not isinstance(blk, dict):
            continue
        btype = str(blk.get("type") or "paragraph")
        btext = sanitize_text(blk.get("text") or "").strip()
        if not btext:
            continue
        remain = max(1, max_body_lines - used_lines)

        if btype == "heading":
            lines, trunc = wrap_text(btext, f_heading, CONTENT_W - 14, max_lines=min(2, remain))
            if lines:
                if used_lines > 0:
                    y += 8
                block_start = y
                for line in lines:
                    if draw is not None:
                        _draw_text_y(draw, x0 + 14, y, line, f_heading, pal["ink_primary"])
                    y += 34
                if draw is not None:
                    draw.rounded_rectangle([x0, block_start + 3, x0 + 4, y - 5], radius=2, fill=tone["bar"])
                used_lines += len(lines)
                y += 6
            if trunc:
                was_truncated = True

        elif btype == "bullet":
            lines, trunc = wrap_text(btext, f_body, CONTENT_W - 26, max_lines=min(6, remain))
            if lines:
                if draw is not None:
                    draw.ellipse([x0 + 5, y + 11, x0 + 13, y + 19], fill=tone["bar"])
                for line in lines:
                    if draw is not None:
                        _draw_text_y(draw, x0 + 24, y, line, f_body, pal["ink_secondary"])
                    y += 34
                used_lines += len(lines)
                y += 4
            if trunc:
                was_truncated = True

        elif btype == "checkbox":
            checked = bool(blk.get("checked"))
            lines, trunc = wrap_text(btext, f_body, CONTENT_W - 32, max_lines=min(4, remain))
            if lines:
                if draw is not None:
                    bx, by = x0 + 2, y + 5
                    if checked:
                        draw.rounded_rectangle([bx, by, bx + 20, by + 20], radius=5, fill=pal["check_on_bg"])
                        draw.line([(bx + 5, by + 10), (bx + 9, by + 14), (bx + 15, by + 6)], fill=pal["check_on_mark"], width=2)
                    else:
                        draw.rounded_rectangle([bx, by, bx + 20, by + 20], radius=5, fill=pal["card_bg"], outline=pal["check_off_border"], width=2)
                for line in lines:
                    if draw is not None:
                        _draw_text_y(draw, x0 + 30, y, line, f_body, pal["ink_muted"] if checked else pal["ink_secondary"])
                    y += 34
                used_lines += len(lines)
                y += 4
            if trunc:
                was_truncated = True

        elif btype == "quote":
            quote_cap = 2 if has_non_quote_blocks else 4
            lines, trunc = wrap_text(btext, f_quote, CONTENT_W - 28, max_lines=min(quote_cap, remain))
            if lines:
                q_h = len(lines) * 31 + 14
                if draw is not None:
                    draw.rounded_rectangle([x0, y, x_right, y + q_h], radius=10, fill=pal["surface_soft"])
                    draw.rounded_rectangle([x0, y + 6, x0 + 4, y + q_h - 6], radius=2, fill=pal["quote_bar"])
                qy = y + 7
                for line in lines:
                    if draw is not None:
                        _draw_text_y(draw, x0 + 18, qy, line, f_quote, pal["ink_muted"])
                    qy += 31
                y += q_h + 12
                used_lines += len(lines)
            if trunc and not has_non_quote_blocks:
                was_truncated = True

        elif btype == "code":
            raw_lines = [sanitize_text(l).rstrip() for l in str(blk.get("text") or "").splitlines()]
            raw_lines = [l for l in raw_lines if l is not None][: min(6, remain)]
            if raw_lines:
                c_line_h = 27
                c_h = len(raw_lines) * c_line_h + 18
                if draw is not None:
                    draw.rounded_rectangle([x0, y, x_right, y + c_h], radius=10, fill=pal["surface_code"], outline=pal["border_soft"], width=1)
                cy = y + 9
                for cl in raw_lines:
                    cfont = _pick_mono_or_sans(cl, f_code, f_code_cjk)
                    fit = truncate_single_line(cl, cfont, CONTENT_W - 28)
                    if draw is not None:
                        _draw_text_y(draw, x0 + 14, cy, fit, cfont, pal["ink_primary"])
                    cy += c_line_h
                y += c_h + 12
                used_lines += len(raw_lines)

        else:  # paragraph
            lines, trunc = wrap_text(btext, f_body, CONTENT_W, max_lines=min(10, remain))
            if lines:
                for line in lines:
                    if draw is not None:
                        _draw_text_y(draw, x0, y, line, f_body, pal["ink_secondary"])
                    y += 34
                used_lines += len(lines)
                y += 8
            if trunc:
                was_truncated = True

    # ---- 8. Commit List
    if commits:
        for idx, cm in enumerate(commits[:8]):
            if not isinstance(cm, dict):
                continue
            sha = sanitize_text(cm.get("sha") or "")[:7]
            msg = sanitize_text(cm.get("message") or "").replace("\n", " ").strip()
            c_author = sanitize_text(cm.get("author") or "").strip()
            row_h = 44
            if draw is not None and idx % 2 == 0:
                draw.rounded_rectangle([x0, y, x_right, y + row_h], radius=10, fill=pal["surface_soft"])
            cx = x0 + 10
            if sha:
                sw = _draw_pill(draw, cx, y + 6, sha, f_meta_mono, tone["pill_bg"], tone["pill_ink"], pad_x=10, height=32, radius=8)
                cx += sw + 12
            author_str = f"@{c_author}" if c_author else ""
            aw = _text_width(f_commit_author, author_str) + 14 if author_str else 0
            msg_fit = truncate_single_line(msg, f_commit_msg, max(120, x_right - 12 - aw - cx))
            if draw is not None:
                mb = f_commit_msg.getbbox(msg_fit or "A")
                my = y + (row_h - (mb[3] - mb[1])) / 2 - mb[1]
                draw.text((cx, my), msg_fit, font=f_commit_msg, fill=pal["ink_primary"])
                if author_str:
                    ab = f_commit_author.getbbox(author_str)
                    ay = y + (row_h - (ab[3] - ab[1])) / 2 - ab[1]
                    draw.text((x_right - 10 - _text_width(f_commit_author, author_str), ay), author_str, font=f_commit_author, fill=pal["ink_muted"])
            y += row_h + 6

        extra_commits = int(spec.get("extraCommits") or 0)
        file_sum = spec.get("fileSummary") if isinstance(spec.get("fileSummary"), dict) else None
        if extra_commits > 0 or file_sum:
            notes = []
            if extra_commits > 0:
                notes.append(f"另有 {extra_commits} 条提交")
            if file_sum:
                fs_parts = []
                if file_sum.get("added"):
                    fs_parts.append(f"+{file_sum['added']} 新增")
                if file_sum.get("modified"):
                    fs_parts.append(f"~{file_sum['modified']} 修改")
                if file_sum.get("removed"):
                    fs_parts.append(f"-{file_sum['removed']} 删除")
                if fs_parts:
                    notes.append("文件变更：" + "  ".join(fs_parts))
            if notes:
                y += 4
                note_line = "  ·  ".join(notes)
                if draw is not None:
                    _draw_text_y(draw, x0 + 6, y, note_line, f_meta, pal["ink_muted"])
                y += 32

    # ---- 9. Image attachment badge / Truncation notice
    image_count = int(spec.get("imageCount") or 0)
    if image_count > 0 or was_truncated:
        y += 4
        cx = x0
        if image_count > 0:
            iw = _draw_pill(
                draw,
                cx,
                y,
                f"原帖附带 {image_count} 张图片，点开链接查看",
                f_meta,
                bg=pal["img_pill_bg"],
                ink=pal["img_pill_ink"],
                border=pal["img_pill_border"],
                pad_x=14,
                height=34,
                radius=10,
            )
            cx += iw + 12
        if was_truncated:
            hint = "内容已节选，完整详情请查看链接"
            hw = _text_width(f_meta, hint)
            if cx > x0 and cx + hw > x_right:
                y += 42
                cx = x0
            if draw is not None:
                hb = f_meta.getbbox(hint)
                hy = y + (34 - (hb[3] - hb[1])) / 2 - hb[1]
                draw.text((cx, hy), hint, font=f_meta, fill=pal["ink_light"])
        y += 44

    # ---- 10. Footer
    y += 10
    if draw is not None:
        draw.line([x0, y, x_right, y], fill=pal["divider"], width=1)
    y += 18

    brand_text = sanitize_text(spec.get("brand") or f"{spec.get('project') or 'GitHub'} Dev Bot").strip()
    footer_path = sanitize_text(spec.get("footerPath") or "").strip()
    bw_brand = _text_width(f_brand, brand_text)
    footer_font = _pick_mono_or_sans(footer_path, f_footer, f_meta)
    path_fit = truncate_single_line(footer_path, footer_font, max(120, CONTENT_W - bw_brand - 20))
    if draw is not None:
        if path_fit:
            _draw_text_y(draw, x0, y, path_fit, footer_font, pal["ink_light"])
        _draw_text_y(draw, x_right - bw_brand, y - 1, brand_text, f_brand, pal["ink_muted"])
    y += 38

    total_height = min(MAX_CARD_HEIGHT, max(240, int(y + OUTER_PAD)))
    return total_height


def render_github_card_png(spec: dict[str, Any]) -> bytes:
    """Render a structured GitHub event Card Spec dict into PNG bytes."""
    theme = resolve_theme(spec)
    pal = PALETTES[theme]
    height = _render_card_pass(spec, None, theme)
    tone_name = str(spec.get("tone") or "blue").lower()
    tone = pal["tones"].get(tone_name, pal["tones"]["blue"])

    img = Image.new("RGBA", (CARD_WIDTH, height), (*pal["canvas_bg"], 255))

    shadow_layer = Image.new("RGBA", (CARD_WIDTH, height), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow_layer)
    sdraw.rounded_rectangle(
        [INNER_X + 2, OUTER_PAD + 6, INNER_X + INNER_W + 2, height - OUTER_PAD + 6],
        radius=24,
        fill=pal["card_shadow"],
    )
    img = Image.alpha_composite(img, shadow_layer)

    draw = ImageDraw.Draw(img)
    card_box = [INNER_X, OUTER_PAD, INNER_X + INNER_W, height - OUTER_PAD]
    draw.rounded_rectangle(card_box, radius=24, fill=pal["card_bg"], outline=pal["card_border"], width=2)

    bar_mask = Image.new("L", (CARD_WIDTH, height), 0)
    mdraw = ImageDraw.Draw(bar_mask)
    mdraw.rounded_rectangle(card_box, radius=24, fill=255)
    mdraw.rectangle([0, OUTER_PAD + 9, CARD_WIDTH, height], fill=0)
    bar_fill = Image.new("RGBA", (CARD_WIDTH, height), (*tone["bar"], 255))
    img.paste(bar_fill, (0, 0), bar_mask)

    draw = ImageDraw.Draw(img)
    _render_card_pass(spec, draw, theme)

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG", optimize=True, compress_level=6)
    return out.getvalue()
