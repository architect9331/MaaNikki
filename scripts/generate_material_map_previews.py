"""Generate transparent material-map previews from the navigation source maps.

The route editor keeps using the original maps (and ``*_bigmap.png`` for wide worlds).
The material map needs isolated terrain instead of the stitched, opaque tiles in the big map:

* ``miraland.png`` is an oversized clean overview and is reduced 4× to 5632×3584.
* The smaller maps already are clean overviews and keep their native resolution.
* Near-black background pixels become transparent; the few edge pixels ramp smoothly.

Usage (development only, requires Pillow)::

    python scripts/generate_material_map_previews.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
NAVIGATION = ROOT / "resource" / "navigation"
MAPS = NAVIGATION / "maps"
OUTPUT = MAPS / "material_preview"

# (source file, reduction factor). The other maps with spawn points are copied at 1×.
MAPS_TO_RENDER = {
    "danqing.png": 1,
    "firework.png": 1,
    "miraland.png": 4,
    "serenity.png": 1,
    "wanxiang.png": 1,
}


def render_alpha_map(source: Path, destination: Path, reduction: int) -> None:
    with Image.open(source) as opened:
        gray = opened.convert("L")
        if reduction > 1:
            gray = gray.reduce(reduction)
        # Keep the terrain gray levels, but make the black background transparent.
        # A short ramp avoids a hard, aliased edge around the land silhouettes.
        alpha = gray.point(lambda value: min(255, value * 16))
        preview = Image.merge("RGBA", (gray, gray, gray, alpha))
        destination.parent.mkdir(parents=True, exist_ok=True)
        preview.save(destination, optimize=True)
        print(f"{destination.relative_to(ROOT)}: {preview.width}x{preview.height}")


def main() -> None:
    Image.MAX_IMAGE_PIXELS = None
    for filename, reduction in MAPS_TO_RENDER.items():
        render_alpha_map(MAPS / filename, OUTPUT / filename, reduction)


if __name__ == "__main__":
    main()
