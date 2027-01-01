"""Offline route-test checks: python/python.exe -B scripts/test_route_test.py."""
import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from daily.route_test import RouteTest, inputs_allowed, resolve_multi_route_document, test_document
from navigation.models import NavigationError

RESOURCE = ROOT / "resource"
DOCUMENT = json.loads((RESOURCE / "routes/daily/xinghai_meteor1.json").read_text(encoding="utf-8"))


class RouteTestChecks(unittest.TestCase):
    def test_current_submission_controller_takes_priority_over_saved_active_tab(self):
        with patch("client_config.active_instance", return_value=None) as saved:
            for mouse, keyboard, allowed in [("Seize", "Seize", True), ("Seize", "SendMessage", False)]:
                controller = {"type": "Win32", "win32": {"mouse": mouse, "keyboard": keyboard}}
                with patch.dict(os.environ, {"PI_CONTROLLER": json.dumps(controller)}):
                    self.assertEqual(inputs_allowed(), allowed)
            with patch.dict(os.environ, {"PI_CONTROLLER": "invalid"}):
                self.assertFalse(inputs_allowed())
            saved.assert_not_called()

    def test_all_dropdown_routes_are_valid_movement_routes(self):
        definition = json.loads((ROOT / "tasks/RouteTest.json").read_text(encoding="utf-8"))
        self.assertTrue(definition["task"][0]["developer_only"])
        for case in definition["option"]["RouteTestMode"]["cases"]:
            params = case.get("pipeline_override", {}).get("MaaNikki_RouteTest", {}).get("custom_action_param", {})
            if params.get("route"):
                model, spec = test_document(RESOURCE, params)
                self.assertEqual(model.map_id, spec.id)
            elif params.get("file"):
                doc = resolve_multi_route_document(RESOURCE, params)
                self.assertEqual(doc.get("kind"), "route_collection")
                for entry in doc["routes"]:
                    model, spec = test_document(RESOURCE, {"mode": "movement", "route": entry["route"]})
                    self.assertEqual(model.map_id, spec.id)
        for case in definition["option"]["RouteTestBottleRoute"]["cases"]:
            if case["name"] == "file":
                continue
            params = case.get("pipeline_override", {}).get("MaaNikki_RouteTest", {}).get("custom_action_param", {})
            model, spec = test_document(RESOURCE, {"mode": "bottle", **params})
            self.assertEqual(model.map_id, spec.id)

    def test_invalid_files_and_task_actions_are_rejected_before_input(self):
        with tempfile.TemporaryDirectory() as directory:
            routes_dir = Path(directory) / "config" / "routes"
            routes_dir.mkdir(parents=True)
            file = routes_dir / "route.json"
            for change in [
                {"points": [{"x": float("nan"), "y": 2}]},
                {"points": [{"x": 1, "y": 2, "radius": -1}]},
                {"points": [{"x": 1, "y": 2, "jump": "false"}]},
                {"map": "missing"}, {"timeout": 10000}, {"points": []},
                {"teleport": {"name": "missing"}},
            ]:
                file.write_text(json.dumps({**DOCUMENT, **change}), encoding="utf-8")
                with self.subTest(change=change), self.assertRaises(NavigationError):
                    test_document(RESOURCE, {"file": str(file)}, allowed_roots=[routes_dir])
            for change in [
                {"points": [{"x": 1, "y": 2, "action": "macro"}]},
                {"points": [{"x": 1, "y": 2, "action": "unsupported_action"}]},
            ]:
                file.write_text(json.dumps({**DOCUMENT, **change}), encoding="utf-8")
                with self.subTest(full_change=change), self.assertRaises(NavigationError):
                    test_document(RESOURCE, {"mode": "full", "file": str(file)}, allowed_roots=[routes_dir])
            for settings in [{"route": "../other"}, {"file": "relative.json"}, {"file": str(file.with_suffix('.exe'))}]:
                with self.subTest(settings=settings), self.assertRaises((NavigationError, ValueError)):
                    test_document(RESOURCE, settings, allowed_roots=[routes_dir])

    def runner(self):
        context = SimpleNamespace(tasker=SimpleNamespace(controller=Mock(), stopping=False),
                                  get_node_data=lambda name: {"action": {"param": {"custom_action_param": {"value": "V"}}}}
                                  if name == "MaaNikki_Key_map" else {})
        rt = RouteTest(context)
        rt.log = Mock()
        return rt

    def test_disabled_mode_sends_no_input(self):
        rt = self.runner()
        with patch.dict(os.environ, {"PI_MAANIKKI_DEV_MODE": "0"}), patch("daily.route_test.TestInputs") as inputs:
            self.assertFalse(rt.run_test({"route": "xinghai_meteor1"}))
            inputs.assert_not_called()
        self.assertIsNone(rt.directory)

    def test_waypoint_ui_logging_does_not_block_held_movement(self):
        rt = self.runner()
        rt.navigation_inputs = SimpleNamespace(held={87}, buttons=set())
        rt.event({"type": "waypoint", "index": 0, "total": 2})
        rt.log.assert_not_called()
        rt.navigation_inputs.held.clear()
        rt.event({"type": "inputs_released"})
        rt.log.assert_called_once()
        self.assertIn("第 1 点", rt.log.call_args.args[0])

    def test_nearest_entry_advances_trial_without_reporting_skipped_points_as_reached(self):
        rt = self.runner()
        rt.trial_document = {}
        rt.publish_trial = Mock()
        rt.event({"type": "route_entry", "index": 14, "distance": .63})
        self.assertEqual(rt.current_local_index, 14)
        self.assertEqual(rt.trial_document["current_index"], 14)
        self.assertIn("前往第 15 点", rt.trial_document["message"])
        self.assertEqual([event["type"] for event in rt.telemetry_events], ["route_entry"])

    def test_snapshot_transmission_and_release_on_success_failure_and_stop(self):
        for outcome in ("success", "failure", "stop"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                rt = self.runner()
                rt.last_capture = np.full((720, 1280, 3), 255, dtype=np.uint8)
                routes_dir = Path(directory) / "config" / "routes"
                routes_dir.mkdir(parents=True)
                file = routes_dir / "route.json"
                original = copy.deepcopy(DOCUMENT)
                file.write_text(json.dumps(original), encoding="utf-8")
                inputs = Mock()
                inputs.foreground.return_value = True
                inputs.focus_details.return_value = {"game_hwnd": 42, "foreground_hwnd": 42}
                navigator = Mock()
                navigator.active_route = None
                navigator.__enter__ = Mock(return_value=navigator)
                navigator.__exit__ = Mock(return_value=False)
                navigator.follow.return_value = SimpleNamespace(dict=lambda: {"x": 1376.31, "y": 971.61})
                if outcome == "failure":
                    navigator.follow.side_effect = NavigationError("游戏已离开前台")
                if outcome == "stop":
                    def stop(model, *, entry_pose=None):
                        rt.context.tasker.stopping = True
                        raise NavigationError("已停止")
                    navigator.follow.side_effect = stop
                def changed_source(model):
                    altered = copy.deepcopy(original)
                    altered["points"][1]["x"] += 100
                    file.write_text(json.dumps(altered), encoding="utf-8")
                teleporter = Mock()
                teleporter.confirmed_regions = []
                teleporter.confirmed_spires = []
                teleporter.prepare.side_effect = changed_source
                ticks = [0]
                def sleep(seconds):
                    ticks[0] += seconds
                rt.background_mode = Mock(return_value=False)
                with patch.dict(os.environ, {"PI_MAANIKKI_DEV_MODE": "1"}), \
                        patch("daily.route_test.ROOT", Path(directory)), \
                        patch("daily.route_test.config_dir", side_effect=lambda r: Path(r) / "config"), \
                        patch("daily.route_test.inputs_allowed", return_value=True), \
                        patch("daily.route_test.focus_game"), \
                        patch("daily.route_test.Locator"), \
                        patch("daily.route_test.TestInputs", return_value=inputs) as bind, \
                        patch("daily.route_test.TestTeleporter", return_value=teleporter), \
                        patch("daily.route_test.create_navigator", return_value=navigator) as navigate, \
                        patch("daily.route_test.time.monotonic", side_effect=lambda: ticks[0]), \
                        patch("daily.route_test.time.sleep", side_effect=sleep):
                    self.assertEqual(rt.run_test({"file": str(file)}), outcome == "success")
                self.assertIs(bind.call_args.args[0], rt.controller)
                self.assertIs(bind.call_args.kwargs["bindings"], rt.game_keys)
                self.assertEqual(rt.game_keys.get("map").code, ord("V"))
                self.assertIsNone(rt.navigation_inputs)
                inputs.release.assert_called_once()
                self.assertIsNone(navigate.call_args.kwargs.get("actions"))
                self.assertEqual(navigator.follow.call_args.args[0].document, original)
                self.assertEqual(json.loads((rt.directory / "route.json").read_text(encoding="utf-8")), original)
                result = json.loads((rt.directory / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(result["success"], outcome == "success")
                if outcome != "success":
                    self.assertTrue((rt.directory / "failure.png").is_file())
                    self.assertEqual(result["stopped"], outcome == "stop")


if __name__ == "__main__":
    unittest.main(verbosity=2)
