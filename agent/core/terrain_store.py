"""Shared terrain heightmap PNG decoder and materials_catalog_v1.json loader."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import time

import cv2
import numpy as np


@dataclass(frozen=True)
class DecodedTerrainHeightmap:
    """Decoded 16-bit quantized terrain heightmap and obstacle/slope masks."""

    px_scale: float
    z_offset: float
    z_scale: float
    width: int
    height: int
    hu16_grid: np.ndarray  # uint16 (H, W), 0 = invalid
    obs_grid: np.ndarray  # bool (H, W)
    slope_deg: np.ndarray | None = None  # float32 (H, W) when requested

    def to_float32_z_map(self) -> np.ndarray:
        """Convert quantized uint16 heights to float32 meters (NaN where invalid)."""
        valid = self.hu16_grid > 0
        return np.where(
            valid,
            self.hu16_grid.astype(np.float32) / self.z_scale + self.z_offset,
            np.nan,
        )


def _read_bgr_image(path: Path) -> np.ndarray | None:
    if not path.is_file():
        return None
    raw = np.fromfile(str(path), dtype=np.uint8)
    if raw.size == 0:
        return None
    return cv2.imdecode(raw, cv2.IMREAD_COLOR)


def load_terrain_manifest(nav_root: Path) -> dict:
    """Load ``terrain/manifest.json`` under ``nav_root`` (empty dict if missing/invalid)."""
    manifest_path = Path(nav_root) / "terrain/manifest.json"
    if not manifest_path.is_file():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def decode_terrain_heightmap_png(
    image_path: Path,
    *,
    px_scale: float = 0.5,
    z_offset: float = -300.0,
    z_scale: float = 64.0,
    include_slope: bool = False,
) -> DecodedTerrainHeightmap | None:
    """Decode packed BGR terrain heightmap PNG (R/G=uint16 height, B0=valid, B1=obs, B2..7=slope)."""
    img = _read_bgr_image(Path(image_path))
    if img is None or img.ndim != 3:
        return None
    h, w = img.shape[:2]
    b = img[:, :, 0]
    g = img[:, :, 1].astype(np.uint16)
    r = img[:, :, 2].astype(np.uint16)
    hu16 = (r << 8) | g
    valid = ((b & 1) != 0) & (hu16 > 0)
    obs_grid = ((b >> 1) & 1) != 0
    hu16_grid = np.where(valid, hu16, np.uint16(0))
    slope_deg = ((b >> 2) & 0x3F).astype(np.float32) if include_slope else None
    return DecodedTerrainHeightmap(
        px_scale=float(px_scale),
        z_offset=float(z_offset),
        z_scale=float(z_scale),
        width=int(w),
        height=int(h),
        hu16_grid=hu16_grid,
        obs_grid=obs_grid,
        slope_deg=slope_deg,
    )


def load_terrain_heightmap(
    nav_root: Path,
    map_id: str,
    *,
    include_slope: bool = False,
) -> tuple[DecodedTerrainHeightmap | None, dict | None]:
    """Load manifest entry and decoded heightmap PNG for ``map_id`` under ``nav_root``."""
    base = Path(nav_root)
    manifest = load_terrain_manifest(base)
    info = manifest.get(map_id) if isinstance(manifest, dict) else None
    default_px_scale = 0.25 if map_id == "miraland" else 0.5
    if isinstance(info, dict) and info.get("image"):
        img_path = base / info["image"]
        px_scale = float(info.get("px_scale", 0.5))
        z_offset = float(info.get("z_offset", -500.0))
        z_scale = float(info.get("z_scale", 10.0))
    else:
        img_path = base / "terrain" / f"{map_id}.png"
        px_scale = float(info.get("px_scale", default_px_scale)) if isinstance(info, dict) else default_px_scale
        z_offset = float(info.get("z_offset", -300.0)) if isinstance(info, dict) else -300.0
        z_scale = float(info.get("z_scale", 64.0)) if isinstance(info, dict) else 64.0
    decoded = decode_terrain_heightmap_png(
        img_path,
        px_scale=px_scale,
        z_offset=z_offset,
        z_scale=z_scale,
        include_slope=include_slope,
    )
    return decoded, (info if isinstance(info, dict) else None)


def load_materials_catalog_json(
    builtin_path: Path | None,
    cache_path: Path | None = None,
    *,
    max_cache_age_s: float = 86400.0 * 30.0,
) -> dict | None:
    """Load ``materials_catalog_v1.json``, preferring the newer/richer source between cache and builtin."""
    cached_data = None
    builtin_data = None
    if cache_path is not None and Path(cache_path).is_file():
        try:
            cp = Path(cache_path)
            if time.time() - cp.stat().st_mtime < max_cache_age_s:
                cached_data = json.loads(cp.read_text(encoding="utf-8"))
        except Exception:
            cached_data = None
    if builtin_path is not None and Path(builtin_path).is_file():
        try:
            builtin_data = json.loads(Path(builtin_path).read_text(encoding="utf-8"))
        except Exception:
            builtin_data = None
    if cached_data is not None and builtin_data is not None:
        c_ver = int(cached_data.get("schema_version") or 0)
        b_ver = int(builtin_data.get("schema_version") or 0)
        c_cats = len(cached_data.get("catalogs") or {})
        b_cats = len(builtin_data.get("catalogs") or {})
        return builtin_data if (b_ver > c_ver or b_cats > c_cats) else cached_data
    return cached_data if cached_data is not None else builtin_data


def load_catalog_pillars(catalog_path: Path) -> dict[str, list[tuple[float, float, float]]]:
    """Load ``pillars`` 3D spire anchor coordinates grouped by map ID from ``materials_catalog_v1.json``."""
    raw = load_materials_catalog_json(catalog_path)
    if not isinstance(raw, dict):
        return {}
    loaded: dict[str, list[tuple[float, float, float]]] = {}
    for mid, pts in (raw.get("pillars") or {}).items():
        loaded[mid] = [(float(p[0]), float(p[1]), float(p[2])) for p in pts if len(p) >= 3]
    return loaded
