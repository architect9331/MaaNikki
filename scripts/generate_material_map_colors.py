"""Generate the colored, transparent cutouts used by the material map.

The route editor keeps using the original ``terrain/*_color.webp`` files, while the material
map gets dedicated RGBA copies.  The transparent PNG previews already describe the visible
terrain silhouette; this script combines that mask with the same-map color artwork:

* Miraland's preview is half the color image's size, so its alpha channel is enlarged 2×.
* The other four previews and color images have identical dimensions.
* The full logical canvas is kept, so material coordinates never need an extra crop offset.

Usage (development only, requires Pillow)::

    python scripts/generate_material_map_colors.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
NAVIGATION = ROOT / "resource" / "navigation"
TERRAIN = NAVIGATION / "terrain"
PREVIEWS = NAVIGATION / "maps" / "material_preview"
OUTPUT = NAVIGATION / "maps" / "material_color"

# map id -> (color source, expected color size, transparent silhouette preview)
MAPS_TO_RENDER = {
    "danqing": ("danqing_color.webp", (3072, 2560), "danqing.png"),
    "firework": ("firework_color.webp", (2048, 1536), "firework.png"),
    "miraland": ("miraland_color.webp", (11264, 7168), "miraland.png"),
    "serenity": ("serenity_color.webp", (2048, 1536), "serenity.png"),
    "wanxiang": ("wanxiang_color.webp", (4096, 3072), "wanxiang.png"),
}


def render_color_map(source: Path, preview: Path, destination: Path, expected_size: tuple[int, int]) -> None:
    with Image.open(source) as opened_color, Image.open(preview) as opened_preview:
        color = opened_color.convert("RGB")
        alpha = opened_preview.convert("RGBA").getchannel("A")

    if color.size != expected_size:
        raise ValueError(f"{source.name}: expected {expected_size}, got {color.size}")
    if alpha.width != color.width or alpha.height != color.height:
        factor_x, remainder_x = divmod(color.width, alpha.width)
        factor_y, remainder_y = divmod(color.height, alpha.height)
        if remainder_x or remainder_y or factor_x != factor_y or factor_x < 1:
            raise ValueError(f"{preview.name}: alpha {alpha.size} cannot be scaled to {color.size}")
        alpha = alpha.resize(color.size, Image.Resampling.LANCZOS)

    preview_rgba = color.convert("RGBA")
    preview_rgba.putalpha(alpha)
    destination.parent.mkdir(parents=True, exist_ok=True)
    preview_rgba.save(destination, "WEBP", quality=90, method=6)

    with Image.open(destination) as saved:
        if saved.size != expected_size or saved.mode != "RGBA":
            raise ValueError(f"{destination.name}: expected RGBA {expected_size}, got {saved.mode} {saved.size}")
    print(f"{destination.relative_to(ROOT)}: {preview_rgba.width}x{preview_rgba.height}, {destination.stat().st_size:,} bytes")


def main() -> None:
    Image.MAX_IMAGE_PIXELS = None
    for map_id, (color_name, expected_size, preview_name) in MAPS_TO_RENDER.items():
        render_color_map(
            TERRAIN / color_name,
            PREVIEWS / preview_name,
            OUTPUT / f"{map_id}.webp",
            expected_size,
        )


if __name__ == "__main__":
    main()
