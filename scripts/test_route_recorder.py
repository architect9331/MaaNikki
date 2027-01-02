"""Route recorder: a big-map view it cannot read must not block the recording."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from daily import route_studio
from daily.route_studio import RouteRecorder
from navigation.vision import Pose

FRAME = np.zeros((720, 1280, 3), np.uint8)


def locator(side):
    return SimpleNamespace(
        spec=SimpleNamespace(id="test", title="测试", width=side, height=side, bigmap_scale=.48),
        coarse=np.zeros((side // 4, side // 4), np.uint8), bigmap_mask=None, previous=None)


class LocateBigmapTest(unittest.TestCase):
    def locate(self, side, **options):
        matcher = Mock()
        matcher.locate.return_value = (None, {})
        with patch.object(route_studio, "bigmap_pose", return_value=(None, {})), \
                patch.object(route_studio, "match_map", return_value=(100, 100, .9, .5)) as sweep:
            result = RouteRecorder._locate_bigmap_frame(FRAME, locator(side), matcher, **options)
        return result, sweep.call_count

    def test_mainland_never_sweeps_the_whole_map(self):
        self.assertEqual(self.locate(22528), (None, 0))

    def test_island_sweeps_until_calibrated(self):
        self.assertEqual(self.locate(2048), ((400.0, 400.0), 16))
        self.assertEqual(self.locate(2048, sweep=False), (None, 0))

    def test_stop_ends_the_sweep(self):
        self.assertEqual(self.locate(2048, cancelled=lambda: True), (None, 0))


class RecordThroughTeleportTest(unittest.TestCase):
    def test_walk_and_attack_are_recorded_after_an_unreadable_map(self):
        # map, map, teleport panel, then the world: walk two steps and attack once.
        views = ["map", "map", "panel", "panel", "world", "world", "world"]
        recorder = RouteRecorder.__new__(RouteRecorder)
        state = {"step": -1}
        recorder.document = {"samples": [], "events": [], "pose": None}
        recorder.game_keys = SimpleNamespace(label=lambda name: "M")
        recorder.log = Mock()
        recorder.pause = Mock()
        recorder.publish = Mock()

        def capture():
            state["step"] += 1
            return FRAME

        def recognize(name, image=None):
            view = views[state["step"]]
            return SimpleNamespace(hit=(view == "world") == (name == "MaaNikki_MainDetected"))

        recorder.capture, recorder.recognize = capture, recognize
        walk = {4: 100.0, 5: 102.0, 6: 104.0}
        loc = locator(22528)
        loc.accept = Mock()
        loc.locate = lambda *args, **kwargs: Pose(walk[state["step"]], 50.0, .9, .2, 90.0, .9, True)
        watcher = Mock()
        watcher.drain.side_effect = lambda: (
            [{"kind": "key", "key": "attack", "hold": .1}] if state["step"] == 5 else [])
        matcher = Mock()
        matcher.locate.side_effect = lambda *args, **kwargs: (
            ((100.0, 50.0), {}) if views[state["step"]] == "map" else (None, {}))
        with patch.object(RouteRecorder, "stopped", property(lambda self: state["step"] >= 6)), \
                patch.object(route_studio, "_load_map_checkpoints", return_value=[]), \
                patch.object(route_studio, "_beep_confirm"), \
                patch.object(route_studio, "MinimapMatcher"), \
                patch.object(route_studio, "BigMapMatcher", return_value=matcher), \
                patch.object(route_studio, "bigmap_pose", return_value=(None, {})), \
                patch.object(route_studio, "match_map") as sweep:
            recorder.loop(SimpleNamespace(foreground=lambda: True), loc, watcher)
        sweep.assert_not_called()
        self.assertEqual(recorder.document["samples"], [[100.0, 50.0], [102.0, 50.0], [104.0, 50.0]])
        attacks = [e for e in recorder.document["events"] if e.get("key") == "attack"]
        self.assertEqual(len(attacks), 1)
        self.assertEqual(attacks[0]["heading"], 90.0)


if __name__ == "__main__":
    unittest.main()
