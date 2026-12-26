"""Architecture dependency gate (AST + Tarjan SCC) and core/ui_grid offline unit tests.

Run with:
    python -B scripts/test_arch_dependencies.py
    python -m unittest scripts/test_arch_dependencies.py
"""
from __future__ import annotations

import ast
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

from core import hooks
from core.file_lock import file_lock
from core.regions import (
    ALL_MAP_REGIONS,
    detect_map_mismatch,
    is_known_non_home_region,
    match_map_region,
)
from core.terrain_store import (
    decode_terrain_heightmap_png,
    load_catalog_pillars,
    load_materials_catalog_json,
    load_terrain_heightmap,
    load_terrain_manifest,
)
from ui_grid.band_ocr import (
    banded_ocr,
    dedupe_ocr_items,
    extract_ocr_items,
    iter_row_chunks,
    iter_vertical_bands,
    ocr_upscaled_roi,
    rect_xywh,
)
from ui_grid.lattice import (
    LatticeSearchSpec,
    detect_occupied_rows,
    detect_periodic_rows,
    generate_lattice_positions,
    has_card_texture,
)
from ui_grid.pearpal_nav import open_pear_pal_entry, page_pear_pal_menu
from ui_grid.scroller import (
    ScrollProfile,
    advance_with_fallback,
    double_scroll_bottom_check,
    grids_visually_same,
    retry_stalled_scroll,
    scale_scroll_dy,
    scroll_and_park,
    scroll_to_top,
)


def _discover_agent_modules(agent_dir: Path = AGENT_DIR) -> dict[str, tuple[Path, bool]]:
    modules: dict[str, tuple[Path, bool]] = {}
    for py_file in sorted(agent_dir.rglob("*.py")):
        rel = py_file.relative_to(agent_dir)
        if "__pycache__" in rel.parts:
            continue
        if rel.name == "__init__.py":
            mod = ".".join(rel.parts[:-1])
            is_pkg = True
        else:
            mod = ".".join(rel.with_suffix("").parts)
            is_pkg = False
        if mod:
            modules[mod] = (py_file, is_pkg)
    return modules


def _is_type_checking_guard(node: ast.AST) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _resolve_import_targets(
    cur_mod: str,
    is_pkg: bool,
    node: ast.Import | ast.ImportFrom,
    modules: dict[str, tuple[Path, bool]],
) -> set[str]:
    targets: set[str] = set()
    if isinstance(node, ast.Import):
        for alias in node.names:
            name = alias.name
            if name in modules:
                targets.add(name)
            else:
                parts = name.split(".")
                for i in range(len(parts) - 1, 0, -1):
                    cand = ".".join(parts[:i])
                    if cand in modules:
                        targets.add(cand)
                        break
    elif isinstance(node, ast.ImportFrom):
        level = node.level
        if level > 0:
            pkg_parts = cur_mod.split(".") if is_pkg else cur_mod.split(".")[:-1]
            if level - 1 <= len(pkg_parts):
                base_parts = pkg_parts[: len(pkg_parts) - (level - 1)]
                base = ".".join(base_parts)
                full_mod = (
                    f"{base}.{node.module}"
                    if (base and node.module)
                    else (node.module or base)
                )
            else:
                full_mod = ""
        else:
            full_mod = node.module or ""

        if full_mod:
            if full_mod in modules:
                targets.add(full_mod)
            for alias in node.names:
                sub = f"{full_mod}.{alias.name}"
                if sub in modules:
                    targets.add(sub)
            if not targets:
                parts = full_mod.split(".")
                for i in range(len(parts) - 1, 0, -1):
                    cand = ".".join(parts[:i])
                    if cand in modules:
                        targets.add(cand)
                        break
    targets.discard(cur_mod)
    return targets


def _build_import_graphs(
    agent_dir: Path = AGENT_DIR,
) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, tuple[Path, bool]]]:
    modules = _discover_agent_modules(agent_dir)
    top_graph: dict[str, set[str]] = {mod: set() for mod in modules}
    all_graph: dict[str, set[str]] = {mod: set() for mod in modules}

    for mod, (py_file, is_pkg) in modules.items():
        tree = ast.parse(py_file.read_text(encoding="utf-8-sig"), filename=str(py_file))

        def walk_body(stmts: list[ast.stmt], in_func: bool) -> None:
            for stmt in stmts:
                if _is_type_checking_guard(stmt):
                    continue
                if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                    targets = _resolve_import_targets(mod, is_pkg, stmt, modules)
                    all_graph[mod].update(targets)
                    if not in_func:
                        top_graph[mod].update(targets)
                elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    walk_body(stmt.body, True)
                elif isinstance(stmt, ast.ClassDef):
                    walk_body(stmt.body, in_func)
                elif isinstance(
                    stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)
                ):
                    walk_body(stmt.body, in_func)
                    if hasattr(stmt, "orelse"):
                        walk_body(stmt.orelse, in_func)
                elif isinstance(stmt, ast.Try):
                    walk_body(stmt.body, in_func)
                    for handler in stmt.handlers:
                        walk_body(handler.body, in_func)
                    walk_body(stmt.orelse, in_func)
                    walk_body(stmt.finalbody, in_func)
                elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                    for case in stmt.cases:
                        walk_body(case.body, in_func)

        walk_body(tree.body, False)

    return top_graph, all_graph, modules


def _tarjan_scc(graph: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    cycles: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)

        for w in sorted(graph.get(v, ())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])

        if lowlink[v] == indices[v]:
            component: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                component.append(w)
                if w == v:
                    break
            if len(component) > 1 or v in graph.get(v, ()):
                cycles.append(sorted(component))

    for node in sorted(graph):
        if node not in indices:
            strongconnect(node)
    return cycles


class ArchitectureDependencyGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.top_graph, cls.all_graph, cls.modules = _build_import_graphs(AGENT_DIR)

    def test_zero_top_level_import_cycles(self):
        self.assertGreater(len(self.modules), 50)
        sccs = _tarjan_scc(self.top_graph)
        self.assertEqual(sccs, [], f"发现顶层导入循环依赖 SCC: {sccs}")

    def test_zero_combined_import_cycles_excluding_type_checking(self):
        sccs = _tarjan_scc(self.all_graph)
        self.assertEqual(sccs, [], f"发现合并导入图（含 lazy import）循环依赖 SCC: {sccs}")

    def test_core_has_zero_upward_business_dependencies(self):
        upper_packages = {
            "action",
            "collection",
            "daily",
            "navigation",
            "wardrobe",
            "map_mask",
            "recognition",
        }
        violations = [
            (src, dst)
            for src, targets in sorted(self.all_graph.items())
            if src == "core" or src.startswith("core.")
            for dst in sorted(targets)
            if dst.split(".")[0] in upper_packages
        ]
        self.assertEqual(violations, [], f"agent/core/* 禁止依赖上层业务包: {violations}")

    def test_wardrobe_decoupled_from_collection_scanner(self):
        violations = [
            (src, dst)
            for src, targets in sorted(self.all_graph.items())
            if src == "wardrobe" or src.startswith("wardrobe.")
            for dst in sorted(targets)
            if dst == "collection.scanner" or dst.startswith("collection.scanner.")
        ]
        self.assertEqual(
            violations, [], f"agent/wardrobe/* 禁止引用 collection.scanner: {violations}"
        )

        # AST check: WardrobeScanner must not inherit InventoryScanner.
        scanner_path = AGENT_DIR / "wardrobe" / "scanner.py"
        tree = ast.parse(scanner_path.read_text(encoding="utf-8-sig"), filename=str(scanner_path))
        cls_nodes = [
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "WardrobeScanner"
        ]
        self.assertEqual(len(cls_nodes), 1, "未找到 WardrobeScanner 类定义")
        base_names = [ast.unparse(base) for base in cls_nodes[0].bases]
        self.assertFalse(
            any("InventoryScanner" in name for name in base_names),
            f"WardrobeScanner 禁止继承 InventoryScanner，实际基类: {base_names}",
        )

        # Runtime inheritance check as well.
        from collection.scanner import InventoryScanner
        from wardrobe.scanner import WardrobeScanner

        self.assertFalse(issubclass(WardrobeScanner, InventoryScanner))

    def test_navigation_has_zero_map_mask_imports(self):
        violations = [
            (src, dst)
            for src, targets in sorted(self.all_graph.items())
            if src == "navigation" or src.startswith("navigation.")
            for dst in sorted(targets)
            if dst == "map_mask" or dst.startswith("map_mask.")
        ]
        self.assertEqual(violations, [], f"agent/navigation/* 禁止导入 map_mask: {violations}")

    def test_collection_has_zero_static_action_imports(self):
        violations = [
            (src, dst)
            for src, targets in sorted(self.top_graph.items())
            if src == "collection" or src.startswith("collection.")
            for dst in sorted(targets)
            if dst == "action" or dst.startswith("action.")
        ]
        self.assertEqual(
            violations, [], f"agent/collection/* 禁止静态导入 action: {violations}"
        )

    def test_dead_badge_classifier_removed(self):
        self.assertFalse(
            (AGENT_DIR / "collection" / "badge_classifier.py").exists(),
            "死代码 agent/collection/badge_classifier.py 应保持已删除状态",
        )



class FileLockTests(unittest.TestCase):
    def test_lock_creates_parent_and_releases_on_normal_and_error_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "nested" / "sub" / "state.lock"
            with file_lock(lock_path):
                self.assertTrue(lock_path.is_file())
                self.assertGreaterEqual(lock_path.stat().st_size, 1)

            # Re-acquiring immediately succeeds after context exit.
            with file_lock(lock_path):
                self.assertTrue(lock_path.is_file())

            # Exception inside context must still release the lock cleanly.
            with self.assertRaisesRegex(RuntimeError, "boom"):
                with file_lock(lock_path):
                    raise RuntimeError("boom")

            with file_lock(lock_path):
                self.assertTrue(lock_path.is_file())


class CoreHooksTests(unittest.TestCase):
    def setUp(self):
        self._orig_factories = dict(hooks._INPUT_ADAPTER_FACTORIES)
        self._orig_stop_hooks = dict(hooks._STOP_HOOKS)
        self._orig_services = dict(hooks._SERVICES)
        hooks._INPUT_ADAPTER_FACTORIES.clear()
        hooks._STOP_HOOKS.clear()
        hooks._SERVICES.clear()

    def tearDown(self):
        hooks._INPUT_ADAPTER_FACTORIES.clear()
        hooks._INPUT_ADAPTER_FACTORIES.update(self._orig_factories)
        hooks._STOP_HOOKS.clear()
        hooks._STOP_HOOKS.update(self._orig_stop_hooks)
        hooks._SERVICES.clear()
        hooks._SERVICES.update(self._orig_services)

    def test_input_adapter_registration_and_creation(self):
        self.assertFalse(hooks.has_input_adapter_factory("foreground"))
        with self.assertRaises(ValueError):
            hooks.register_input_adapter_factory("invalid", lambda *a, **kw: None)
        with self.assertRaises(RuntimeError):
            hooks.create_input_adapter("foreground", "ctrl", lambda: False)

        created = {}

        def fake_factory(controller, stopped, **kwargs):
            created["args"] = (controller, stopped, kwargs)
            return SimpleNamespace(hwnd=42, window_only=False)

        hooks.register_input_adapter_factory("foreground", fake_factory)
        self.assertTrue(hooks.has_input_adapter_factory("foreground"))
        adapter = hooks.create_input_adapter("foreground", "ctrl_obj", "stop_fn", extra=1)
        self.assertEqual(adapter.hwnd, 42)
        self.assertEqual(created["args"], ("ctrl_obj", "stop_fn", {"extra": 1}))

    def test_stop_hooks_register_unregister_and_error_isolation(self):
        calls = []
        hooks.register_stop_hook("first", lambda session: calls.append(("first", session)))

        def broken(_session):
            raise RuntimeError("hook failure")

        hooks.register_stop_hook("broken", broken)
        hooks.register_stop_hook("second", lambda session: calls.append(("second", session)))

        with patch("core.hooks.traceback.print_exc"):
            hooks.run_stop_hooks("sess-1")

        self.assertEqual(calls, [("first", "sess-1"), ("second", "sess-1")])

        calls.clear()
        hooks.unregister_stop_hook("first")
        hooks.unregister_stop_hook("broken")
        hooks.run_stop_hooks("sess-2")
        self.assertEqual(calls, [("second", "sess-2")])

    def test_service_registry(self):
        self.assertIsNone(hooks.get_service("missing"))
        fn = lambda x: x + 1
        hooks.register_service("demo", fn)
        self.assertIs(hooks.get_service("demo"), fn)


class CoreRegionsTests(unittest.TestCase):
    def test_match_map_region_exact_prefix_and_starsea(self):
        self.assertIsNone(match_map_region(""))
        self.assertIsNone(match_map_region("未知神秘之地"))
        self.assertEqual(match_map_region("花愿镇"), "miraland")
        self.assertEqual(match_map_region("彩靥城集市"), "wanxiang")
        self.assertEqual(match_map_region("花焰群岛"), "firework")
        self.assertEqual(match_map_region("无忧岛"), "serenity")
        self.assertEqual(match_map_region("丹青屿"), "danqing")
        # 4+ character region names match by 3-character prefix.
        self.assertEqual(match_map_region("白日梦"), "miraland")
        # Default OVERLAY_MAP_REGIONS excludes starsea; ALL_MAP_REGIONS includes it.
        self.assertIsNone(match_map_region("星海"))
        self.assertEqual(match_map_region("星海", regions=ALL_MAP_REGIONS), "starsea")

    def test_is_known_non_home_region(self):
        self.assertTrue(is_known_non_home_region("花愿镇"))
        self.assertTrue(is_known_non_home_region("星海"))
        self.assertTrue(is_known_non_home_region("彩靥城"))
        self.assertFalse(is_known_non_home_region("暖暖的小岛"))

    def test_detect_map_mismatch(self):
        self.assertFalse(detect_map_mismatch("", "miraland", "奇迹大陆"))
        self.assertFalse(detect_map_mismatch("花愿镇", "miraland", "奇迹大陆"))
        self.assertFalse(detect_map_mismatch("我的家园", "home", "家园"))
        self.assertFalse(detect_map_mismatch("星海", "starsea", "星海"))

        self.assertTrue(detect_map_mismatch("星海", "miraland", "奇迹大陆"))
        self.assertTrue(detect_map_mismatch("暖暖家园", "miraland", "奇迹大陆"))
        self.assertTrue(detect_map_mismatch("花愿镇", "starsea", "星海"))
        self.assertTrue(detect_map_mismatch("花愿镇", "wanxiang", "万相境"))
        self.assertTrue(detect_map_mismatch("花愿镇", "home", "家园"))
        self.assertTrue(detect_map_mismatch("星海", "home", "家园"))


class TerrainStoreTests(unittest.TestCase):
    @staticmethod
    def _encode_bgr_png(
        path: Path,
        hu16: np.ndarray,
        valid: np.ndarray,
        obs: np.ndarray,
        slope: np.ndarray,
    ) -> None:
        h, w = hu16.shape
        bgr = np.zeros((h, w, 3), dtype=np.uint8)
        bgr[:, :, 2] = (hu16 >> 8).astype(np.uint8)
        bgr[:, :, 1] = (hu16 & 0xFF).astype(np.uint8)
        b_chan = (
            (valid.astype(np.uint8) & 1)
            | ((obs.astype(np.uint8) & 1) << 1)
            | ((slope.astype(np.uint8) & 0x3F) << 2)
        )
        bgr[:, :, 0] = b_chan
        ok, buf = cv2.imencode(".png", bgr)
        assert ok
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(buf.tobytes())

    def test_bgr_heightmap_encode_decode_roundtrip_and_invalid_handling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            png_path = root / "terrain" / "sample.png"
            hu16 = np.array([[0, 1280], [25600, 65535]], dtype=np.uint16)
            valid = np.array([[1, 1], [0, 1]], dtype=np.uint8)
            obs = np.array([[0, 1], [1, 0]], dtype=np.uint8)
            slope = np.array([[0, 15], [45, 63]], dtype=np.uint8)
            self._encode_bgr_png(png_path, hu16, valid, obs, slope)

            decoded = decode_terrain_heightmap_png(
                png_path, px_scale=0.5, z_offset=-100.0, z_scale=64.0, include_slope=True
            )
            self.assertIsNotNone(decoded)
            self.assertEqual((decoded.width, decoded.height), (2, 2))
            # (0,0) has hu16==0 -> invalid; (1,0) has valid==0 -> invalid.
            np.testing.assert_array_equal(
                decoded.hu16_grid, np.array([[0, 1280], [0, 65535]], dtype=np.uint16)
            )
            np.testing.assert_array_equal(
                decoded.obs_grid, np.array([[False, True], [True, False]])
            )
            np.testing.assert_array_equal(
                decoded.slope_deg, np.array([[0.0, 15.0], [45.0, 63.0]], dtype=np.float32)
            )
            z_map = decoded.to_float32_z_map()
            self.assertTrue(np.isnan(z_map[0, 0]))
            self.assertTrue(np.isnan(z_map[1, 0]))
            self.assertAlmostEqual(float(z_map[0, 1]), 1280.0 / 64.0 - 100.0, places=4)
            self.assertAlmostEqual(float(z_map[1, 1]), 65535.0 / 64.0 - 100.0, places=3)

            # include_slope=False omits slope array.
            no_slope = decode_terrain_heightmap_png(png_path, include_slope=False)
            self.assertIsNone(no_slope.slope_deg)

            # Missing / empty / corrupted files return None cleanly.
            self.assertIsNone(decode_terrain_heightmap_png(root / "missing.png"))
            empty_png = root / "empty.png"
            empty_png.write_bytes(b"")
            self.assertIsNone(decode_terrain_heightmap_png(empty_png))
            bad_png = root / "bad.png"
            bad_png.write_bytes(b"not-a-png")
            self.assertIsNone(decode_terrain_heightmap_png(bad_png))

    def test_manifest_heightmap_and_catalog_loaders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(load_terrain_manifest(root), {})

            manifest_path = root / "terrain" / "manifest.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text("{bad json", encoding="utf-8")
            self.assertEqual(load_terrain_manifest(root), {})

            # Fallback without manifest uses map-specific default px_scale.
            hu16 = np.array([[1000]], dtype=np.uint16)
            self._encode_bgr_png(
                root / "terrain" / "miraland.png",
                hu16,
                np.array([[1]], dtype=np.uint8),
                np.array([[0]], dtype=np.uint8),
                np.array([[10]], dtype=np.uint8),
            )
            decoded, info = load_terrain_heightmap(root, "miraland")
            self.assertIsNone(info)
            self.assertAlmostEqual(decoded.px_scale, 0.25)

            # With manifest override.
            manifest_path.write_text(
                '{"custom": {"image": "terrain/miraland.png", "px_scale": 1.0, "z_offset": -20.0, "z_scale": 10.0}}',
                encoding="utf-8",
            )
            decoded2, info2 = load_terrain_heightmap(root, "custom")
            self.assertIsNotNone(info2)
            self.assertAlmostEqual(decoded2.px_scale, 1.0)
            self.assertAlmostEqual(decoded2.z_offset, -20.0)

            # Catalog JSON selection prefers richer/newer builtin over stale cache.
            builtin = root / "builtin.json"
            cache = root / "cache.json"
            cache.write_text(
                '{"schema_version": 1, "catalogs": {"a": 1}, "pillars": {"m": [[1, 2, 3], [9]]}}',
                encoding="utf-8",
            )
            builtin.write_text(
                '{"schema_version": 2, "catalogs": {"a": 1, "b": 2}, "pillars": {"m": [[4, 5, 6]]}}',
                encoding="utf-8",
            )
            loaded = load_materials_catalog_json(builtin, cache)
            self.assertEqual(loaded["schema_version"], 2)
            self.assertEqual(load_catalog_pillars(cache), {"m": [(1.0, 2.0, 3.0)]})



class UiGridTests(unittest.TestCase):
    def test_band_ocr_helpers_and_cross_band_dedupe(self):
        self.assertIsNone(rect_xywh(None))
        self.assertIsNone(rect_xywh(123))
        self.assertIsNone(rect_xywh([1, 2, 3]))
        self.assertEqual(rect_xywh([1, 2, 3, 4]), (1, 2, 3, 4))
        self.assertEqual(rect_xywh(SimpleNamespace(x=10, y=20, w=30, h=40)), (10, 20, 30, 40))

        self.assertEqual(extract_ocr_items(None), [])
        self.assertEqual(extract_ocr_items(SimpleNamespace(hit=False, filtered_results=["a"])), [])
        self.assertEqual(
            extract_ocr_items(SimpleNamespace(hit=False, all_results=["a", "b"]), include_all=True),
            ["a", "b"],
        )
        self.assertEqual(
            extract_ocr_items(SimpleNamespace(hit=True, filtered_results=None, best_result="top")),
            ["top"],
        )

        self.assertEqual(iter_vertical_bands(100, 100), [])
        self.assertEqual(iter_vertical_bands(100, 500, band_height=620, overlap=40), [(100, 400)])
        bands = iter_vertical_bands(0, 1300, band_height=620, overlap=40)
        self.assertEqual(bands, [(0, 620), (580, 620), (1160, 140)])
        self.assertEqual(list(iter_row_chunks([1, 2, 3, 4, 5], chunk_size=2)), [[1, 2], [3, 4], [5]])

        item_a = SimpleNamespace(text="A", box=[100, 600, 40, 20])
        item_dup = SimpleNamespace(text="A_dup", box=[104, 603, 40, 20])
        item_far = SimpleNamespace(text="B", box=[160, 600, 40, 20])
        item_nobox = SimpleNamespace(text="C", box=None)
        merged = dedupe_ocr_items([item_a, item_dup, item_far, item_nobox], center_dx=12.0, center_dy=10.0)
        self.assertEqual([x.text for x in merged], ["A", "B", "C"])

        # banded_ocr: tall ROI splits into overlapping bands and deduplicates overlap item.
        seen_rois = []

        class FakeRt:
            def recognize(self, _node, param, image=None):
                seen_rois.append(param["roi"])
                y = param["roi"][1]
                if y == 0:
                    return SimpleNamespace(hit=True, filtered_results=[item_a])
                return SimpleNamespace(hit=True, filtered_results=[item_dup, item_far])

        items = banded_ocr(
            FakeRt(),
            [0, 0, 500, 1000],
            np.zeros((1000, 500, 3), dtype=np.uint8),
            max_single_height=720,
            band_height=620,
            overlap=40,
        )
        self.assertEqual(len(seen_rois), 2)
        self.assertEqual([x.text for x in items], ["A", "B"])

        # ocr_upscaled_roi: empty crop -> None; normal crop -> resized + padded.
        captured_shape = {}

        class ResizeRt:
            def recognize(self, _node, param, image=None):
                captured_shape["shape"] = image.shape[:2]
                captured_shape["param"] = param
                return "ok"

        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        self.assertIsNone(ocr_upscaled_roi(ResizeRt(), frame, [200, 200, 10, 10]))
        self.assertEqual(
            ocr_upscaled_roi(ResizeRt(), frame, [10, 10, 20, 15], scale=2.0, pad=5, only_rec=True),
            "ok",
        )
        self.assertEqual(captured_shape["shape"], (40, 50))
        self.assertTrue(captured_shape["param"]["only_rec"])

    def test_lattice_periodic_row_detection_and_occupancy(self):
        ys = generate_lattice_positions(
            100.0, 0.0, 50.0, 100.0, 250.0, strict_lower=True, strict_upper=True
        )
        self.assertEqual(ys, [150, 200])

        # Synthetic periodic rows at y = 139 + k * 117.
        true_rows = [139 + k * 117 for k in range(5)]
        spec = LatticeSearchSpec(
            nominal_pitch=117.0,
            coarse_steps=39,
            pitch_delta=2.0,
            pitch_steps=9,
            phase_delta=4.0,
            phase_steps=9,
            origin_y=120.0,
            min_eval_y=120.0,
            max_eval_y=640.0,
            min_keep_y=130,
            max_keep_y=630,
        )

        def score_row(y: int) -> float:
            dist = min(abs(y - ty) for ty in true_rows)
            return float(np.exp(-0.5 * (dist / 2.5) ** 2))

        found = detect_periodic_rows(spec, score_row)
        self.assertEqual(len(found), len(true_rows))
        for got, exp in zip(found, true_rows):
            self.assertLessEqual(abs(got - exp), 2)

        # Smooth crop -> False; checkerboard texture -> True; tiny crop -> False.
        self.assertFalse(has_card_texture(np.full((1, 10), 120, dtype=np.uint8), min_std=5, edge_threshold=10, min_edge_ratio=0.1))
        self.assertFalse(has_card_texture(np.full((32, 32), 120, dtype=np.uint8), min_std=5, edge_threshold=10, min_edge_ratio=0.1))
        checker = np.indices((32, 32)).sum(axis=0) % 2 * 200
        self.assertTrue(has_card_texture(checker.astype(np.uint8), min_std=10, edge_threshold=20, min_edge_ratio=0.5))

        # Occupied row contiguity & partial left-aligned stop.
        occupancy = {
            100: [],
            200: [0, 1, 2],
            300: [0, 1],
            400: [0, 1, 2],
        }
        rows = detect_occupied_rows(
            [100, 200, 300, 400],
            3,
            lambda y, col: col in occupancy[y],
            stop_on_partial_left_aligned=True,
        )
        self.assertEqual(rows, [(200, [0, 1, 2]), (300, [0, 1])])

    def test_scroller_visual_similarity_and_profile_flows(self):
        self.assertEqual(scale_scroll_dy(1000, scale=0.5), 500)
        profile = ScrollProfile(
            target=(300, 200),
            park_point=(640, 36),
            clamp_park=False,
            pre_pause=0.0,
            post_pause=0.0,
            park_pause=0.0,
            top_max_steps=4,
            double_scroll_confirm=True,
            retry_points=((320, 220),),
            retry_waits=(0.0, 0.0),
        )

        # grids_visually_same: None/shape mismatch, NCC path, fallback absdiff path.
        rng = np.random.default_rng(7)
        frame_a = rng.integers(0, 255, (120, 160, 3), dtype=np.uint8)
        frame_b = frame_a.copy()
        frame_diff = np.roll(frame_a, 25, axis=0)
        self.assertFalse(grids_visually_same(None, frame_a))
        self.assertFalse(grids_visually_same(frame_a, frame_a[:60]))
        self.assertTrue(
            grids_visually_same(
                frame_a,
                frame_b,
                occupied_rows=[(20, 3), (60, 3)],
                row_band_fn=lambda _img, y, _cols: (y, y + 30, 10, 150),
            )
        )
        self.assertFalse(
            grids_visually_same(
                frame_a,
                frame_diff,
                occupied_rows=[(20, 3), (60, 3)],
                row_band_fn=lambda _img, y, _cols: (y, y + 30, 10, 150),
            )
        )
        self.assertTrue(
            grids_visually_same(
                frame_a, frame_b, fallback_slice_fn=lambda img: (0, img.shape[0], 0, img.shape[1])
            )
        )
        self.assertFalse(
            grids_visually_same(
                frame_a, frame_diff, fallback_slice_fn=lambda img: (0, img.shape[0], 0, img.shape[1])
            )
        )

        # Fake runtime for scroll_and_park / scroll_to_top / advance_with_fallback / retry_stalled_scroll.
        frames = [
            np.full((40, 40, 3), 10, dtype=np.uint8),
            np.full((40, 40, 3), 20, dtype=np.uint8),
            np.full((40, 40, 3), 20, dtype=np.uint8),
            np.full((40, 40, 3), 20, dtype=np.uint8),
        ]
        idx = {"i": 0}
        actions = []

        class StubRt:
            stopped = False

            def action(self, kind, **kw):
                actions.append((kind, kw))
                return True

            def pause(self, _s):
                return True

            def capture(self):
                f = frames[min(idx["i"], len(frames) - 1)]
                idx["i"] += 1
                return f

        rt = StubRt()
        got = scroll_and_park(rt, -1200, profile)
        self.assertIsNotNone(got)
        self.assertEqual([a[0] for a in actions], ["TouchMove", "Scroll", "TouchMove"])

        # scroll_to_top with double_confirm.
        top_frame = scroll_to_top(
            rt,
            profile,
            same_fn=lambda a, b: bool(np.array_equal(a, b)),
            initial_frame=frames[0],
            double_confirm=True,
        )
        self.assertTrue(np.array_equal(top_frame, frames[1]))

        # advance_with_fallback: first divisor returns delta=None -> rewinds -> second divisor succeeds.
        scroll_log = []
        seq = [
            np.full((20, 20, 3), 50, dtype=np.uint8),  # divisor 1 fail (delta=None)
            np.full((20, 20, 3), 10, dtype=np.uint8),  # rewind
            np.full((20, 20, 3), 90, dtype=np.uint8),  # divisor 2 ok (delta=116)
        ]
        seq_i = {"i": 0}

        class FallbackRt(StubRt):
            def action(self, kind, **kw):
                if kind == "Scroll":
                    scroll_log.append(kw["dy"])
                return True

            def capture(self):
                out = seq[seq_i["i"]]
                seq_i["i"] += 1
                return out

        res = advance_with_fallback(
            FallbackRt(),
            np.full((20, 20, 3), 10, dtype=np.uint8),
            -1800,
            profile,
            same_fn=lambda a, b: bool(np.array_equal(a, b)),
            measure_fn=lambda _a, b: 116 if int(b[0, 0, 0]) == 90 else None,
        )
        self.assertTrue(res.moved)
        self.assertFalse(res.at_bottom)
        self.assertEqual(res.delta, 116)
        self.assertEqual(res.attempt_dy, -900)
        self.assertEqual(scroll_log, [-1800, 1800, -900])

        # double_scroll_bottom_check confirms at_bottom only after second delta == 0.
        calls = iter([(frame_a, 0), (frame_a, 0)])
        _after, delta, at_bottom, failed = double_scroll_bottom_check(
            lambda _f, _g: next(calls), frame_a, 0
        )
        self.assertEqual((delta, at_bottom, failed), (0, True, False))

        # retry_stalled_scroll succeeds on second point.
        retry_frames = [frame_a, frame_diff]
        ri = {"i": 0}

        class RetryRt(StubRt):
            def capture(self):
                out = retry_frames[ri["i"]]
                ri["i"] += 1
                return out

        recovered = retry_stalled_scroll(
            RetryRt(), frame_a, -600, profile, moved_fn=lambda a, b: not np.array_equal(a, b)
        )
        self.assertIs(recovered, frame_diff)

    def test_pearpal_nav_paging_and_open_entry(self):
        # 1. Found after one page click.
        state = {"page": 0}

        class NavRt:
            def __init__(self):
                self.clicks = []
                self.ui = SimpleNamespace(
                    find_menu_entry=lambda **_kw: False,
                    menu=lambda: True,
                    enter_page=lambda fn, _ready, source=None: bool(fn()),
                )

            def capture(self):
                return f"frame-{state['page']}"

            def hit(self, node, image=None):
                if node == "MaaNikki_MenuReady":
                    return True
                if node == "TargetEntrance":
                    return state["page"] >= 1
                return False

            def action(self, kind, **kw):
                if kind == "Click":
                    self.clicks.append(kw["target"])
                    state["page"] += 1
                return True

            def pause(self, _s):
                return True

            def click_template(self, _node, verify=False):
                return True

        rt = NavRt()
        found, already_ready = page_pear_pal_menu(rt, "TargetEntrance", pause_seconds=0.0)
        self.assertEqual((found, already_ready), (True, False))
        self.assertEqual(len(rt.clicks), 1)

        # 2. Menu closes and ready_node is already open.
        class ReadyAfterClickRt(NavRt):
            def hit(self, node, image=None):
                if node == "TargetReady":
                    return state["page"] >= 2
                if node == "MaaNikki_MenuReady":
                    return state["page"] < 2
                return False

        state["page"] = 1
        found2, already_ready2 = page_pear_pal_menu(
            ReadyAfterClickRt(), "TargetEntrance", ready_node="TargetReady", pause_seconds=0.0
        )
        self.assertEqual((found2, already_ready2), (False, True))

        # 3. open_pear_pal_entry succeeds via paging + enter_page.
        state["page"] = 0
        self.assertTrue(
            open_pear_pal_entry(
                NavRt(),
                "TargetEntrance",
                "TargetReady",
                pause_seconds=0.0,
            )
        )


if __name__ == "__main__":
    unittest.main()
