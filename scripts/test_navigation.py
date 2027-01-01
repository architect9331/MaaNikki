"""Mini-map global matching regressions: python/python.exe -B scripts/test_navigation.py."""
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from navigation.models import NavigationError, Point, Route, load_route
from navigation.geometry import nearest_route_point, route_distance
from navigation.vision import Locator, Pose
from navigation.controller import ForegroundInput, relative_camera
from navigation.daily_route import RouteActions
from navigation.engine import Navigator
from navigation.insect import Insect
from navigation.teleport import Teleporter


class GlobalMatchTests(unittest.TestCase):
    def setUp(self):
        self.image = np.random.default_rng(9).integers(0, 255, (80, 100), dtype=np.uint8)
        self.patch = self.image[30:36, 40:46].copy()

    def test_smaller_bigmap_response_mask_keeps_minimap_center_coordinates(self):
        # 75x95 correlation response, with a legacy 70x90 center mask.
        mask = np.zeros((70, 90), dtype=np.uint8)
        mask[28, 38] = 255
        x, y, score, detail = Locator.match(self.image, self.patch, peak_mask=mask)
        expected = Locator.match(self.image, self.patch)
        self.assertAlmostEqual(x, expected[0])
        self.assertAlmostEqual(y, expected[1])
        self.assertGreater(score, .99)

    def test_existing_response_mask_behavior_is_unchanged(self):
        unmasked = Locator.match(self.image, self.patch)
        masked = Locator.match(self.image, self.patch, peak_mask=np.full((80, 100), 255, dtype=np.uint8))
        self.assertEqual(masked, unmasked)

    def test_forbidden_centers_stay_forbidden(self):
        mask = np.zeros((70, 90), dtype=np.uint8)
        with self.assertRaises(NavigationError):
            Locator.match(self.image, self.patch, peak_mask=mask)


class CheckpointPositionTests(unittest.TestCase):
    def setUp(self):
        locator = SimpleNamespace(spec=SimpleNamespace(bigmap_scale=.5),
                                  coarse=np.zeros((600, 600), np.uint8), bigmap_mask=None)
        self.tp = Teleporter(Mock(), locator)
        self.tp.check = Mock()
        self.tp.pan = Mock()
        self.tp.rt.capture.return_value = np.zeros((720, 1280, 3), np.uint8)
        self.match = self.enterContext(patch("navigation.teleport.match_map"))

    def test_first_view_uses_verified_local_position_not_checkpoint_as_center(self):
        self.match.side_effect = [(510, 420, .18, .12), (180, 135, .48, .09)]
        self.tp.refine_player_pose = Mock(side_effect=lambda frame, pose: (
            (1040, 1000, .65, .08) if pose[:2] == (1040, 1000) else pose))
        self.assertEqual(self.tp.center(1000, 1000), [560, 360])
        self.tp.pan.assert_not_called()
        self.assertEqual(self.tp.map_diagnostics[-1]["method"], "bounded_local_peak")

    def test_strong_local_peak_without_tile_agreement_never_moves_map(self):
        self.match.side_effect = [(510, 420, .18, .12), (180, 135, .95, .09)]
        self.tp.refine_player_pose = Mock(side_effect=lambda frame, pose: pose)
        with self.assertRaises(NavigationError):
            self.tp.center(1000, 1000)
        self.tp.pan.assert_not_called()

    def test_valid_global_match_wins_and_next_hint_tracks_drag(self):
        self.match.side_effect = [(300, 250, .85, .1), (260, 250, .8, .1)]
        with patch.object(self.tp, "locate_map", wraps=self.tp.locate_map) as locate:
            self.assertEqual(self.tp.center(1000, 1000), [560, 360])
        self.assertEqual(self.match.call_count, 2)
        self.assertEqual(locate.call_args_list[1].kwargs["expected"], (1040, 1000))


class RouteEntryTests(unittest.TestCase):
    def setUp(self):
        self.points = (Point(0, 0, action="key"), Point(40, 0), Point(40, 80, 1, action="face"))
        self.route = Route("test", "miraland", self.points, 6, 30, None,
                           {"teleport": {"x": 0, "y": 0}})
        self.rt = Mock(stopped=False)
        self.locator = Mock()
        self.locator.spec.id = self.route.map_id
        self.tp = Teleporter(self.rt, self.locator)
        self.tp.transport = Mock()
        self.action = Mock(gingerbread_proximity=False)
        self.action.is_gingerbread_proximity_point.return_value = False
        self.events = []
        self.nav = Navigator(self.locator, Mock(), Mock(), lambda: False, Mock(),
                             self.events.append, point_action=self.action, wasd_mode=True)

    def test_clamped_projection_and_teleport_break(self):
        self.assertEqual(nearest_route_point(Point(44, 32), self.points), (2, 40, 32, 4))
        self.assertEqual(nearest_route_point(Point(43, -4), self.points), (1, 40, 0, 5))
        self.assertEqual(nearest_route_point(Point(-3, 4), self.points), (0, 0, 0, 5))
        points = (Point(0, 0), Point(100, 0, action="teleport"), Point(100, 0), Point(100, 60))
        self.assertEqual(route_distance(Point(50, 0), points), 50)
        self.assertEqual(nearest_route_point(Point(100, 0), points).index, 1)
        self.assertEqual(nearest_route_point(Point(97, 40), points), (3, 100, 40, 3))
        self.assertEqual(route_distance(Point(0, 0), []), float("inf"))

    def test_global_match_then_walk_to_projection_and_original_action(self):
        pose = Pose(46, 32, .9, .1, 0, 1)
        self.locator.locate.return_value = pose
        entry = self.tp.prepare(self.route)
        self.assertEqual(entry, pose)
        self.assertEqual([c.args[1] for c in self.locator.locate.call_args_list], [None, (46, 32)])
        self.tp.transport.assert_not_called()
        self.nav.observe = Mock(side_effect=[pose, Pose(40, 80, .9, .1, 0, 1)])
        self.nav._ensure_float_press_mode = Mock(return_value=False)
        self.nav._settle_precise_arrival = Mock(return_value=True)
        moves = []

        def move(state, target, *args):
            moves.append((state.index, target.x, target.y, target.action))
            state.pose = Pose(target.x, target.y, .9, .1, 0, 1)

        self.nav._step_wasd_follow = move
        self.nav.follow(self.route, entry_pose=entry)
        self.assertEqual(self.nav.observe.call_args_list[0].args[0], (46, 32))
        self.assertEqual(moves, [(2, 40, 32, ""), (2, 40, 80, "face")])
        self.action.assert_called_once_with(self.points[-1])
        self.assertEqual([e["index"] for e in self.events if e["type"] == "waypoint"], [2])

    def test_on_segment_goes_forward_and_preserves_coincident_actions(self):
        pose = Pose(40, 32, .9, .1, 0, 1)
        self.route.document.clear()
        self.locator.locate.return_value = pose
        self.assertEqual(self.tp.prepare(self.route), pose)
        self.assertEqual(self.nav._route_entry(self.route, pose), (2, None))
        self.assertEqual(self.nav._route_entry(self.route, Pose(.3, 0, .9, .1, 0, 1)), (0, None))
        points = (Point(0, 0), Point(40, 32, action="key"), Point(40, 32, action="face"), Point(80, 32))
        route = Route("test", "miraland", points, 6, 30, None, {})
        self.assertEqual(self.nav._route_entry(route, Pose(40.2, 32, .9, .1, 0, 1)), (1, None))

    def test_outside_radius_unreliable_or_moving_falls_back_to_transport(self):
        good = Pose(46, 32, .9, .1, 0, 1)
        for other in (Pose(46.1, 32, .9, .1, 0, 1), Pose(46, 34, .9, .1, 0, 1),
                      Pose(46, 32, .5, .1, 0, 1), Pose(46, 32, .9, .1, None, 0)):
            with self.subTest(pose=other):
                self.tp.transport.reset_mock()
                self.locator.locate.side_effect = [good, other]
                self.assertIsNone(self.tp.prepare(self.route))
                self.tp.transport.assert_called_once_with(self.route.document["teleport"])

    def test_teleport_gap_is_not_an_entry_even_when_stationary(self):
        points = (Point(0, 0), Point(100, 0, action="teleport"), Point(100, 60))
        route = Route("islands", "miraland", points, 6, 30, None, self.route.document)
        self.locator.locate.return_value = Pose(50, 0, .9, .1, 0, 1)
        self.assertIsNone(self.tp.prepare(route))
        self.tp.transport.assert_called_once_with(route.document["teleport"])

    def test_setup_moved_off_route_never_starts_walking(self):
        self.nav.observe = Mock(return_value=Pose(60, 32, .9, .1, 0, 1))
        with self.assertRaisesRegex(NavigationError, "路线附近"):
            self.nav.follow(self.route, entry_pose=Pose(40, 32, .9, .1, 0, 1))
        self.nav.inputs.key_down.assert_not_called()
        self.action.assert_not_called()

    def test_start_of_a_closed_lap_does_not_skip_to_the_finish(self):
        loop = load_route(Path(__file__).resolve().parents[1] / "resource", "xinghai_crystal_tree_loop")
        origin = loop.points[0]
        pose = Pose(origin.x - .3, origin.y + .3, .9, .1, 0, 1)
        self.assertEqual(nearest_route_point(pose, loop.points).index, len(loop.points) - 1)
        self.assertEqual(self.nav._route_entry(loop, pose), (0, None))

    def test_small_start_tolerance_does_not_rewind_to_an_invalid_first_point(self):
        route = Route("narrow", "miraland", self.points, 1, 30, None, {})
        # This is on the first segment, inside point 0's action radius but
        # outside the start guard enforced before navigating to point 0.
        self.assertEqual(self.nav._route_entry(route, Pose(2, 0, .9, .1, 0, 1)), (1, None))

    def test_no_jump_probe_when_all_jump_segments_are_behind_us(self):
        route = load_route(Path(__file__).resolve().parents[1] / "resource", "jusen_dock_farm")
        self.nav.current_index = len(route.points) - 1
        self.nav.walking_detector = Mock(return_value=True)
        self.assertFalse(self.nav._ensure_float_press_mode(Mock(), route, 0, 100))
        self.nav.inputs.key_down.assert_not_called()


class SteeringTests(unittest.TestCase):
    def navigator(self, heading, effects=None):
        inputs = Mock(window_only=False)
        navigator = Navigator(Mock(), inputs, Mock(), lambda: False, Mock(return_value=True), wasd_mode=False)
        navigator.turn_ratio = 12
        navigator.motion = Mock()
        state = SimpleNamespace(heading=heading)
        pose = lambda: Pose(0, 0, 1, 1, state.heading, 1)
        navigator.observe = Mock(side_effect=lambda hint: pose())
        navigator.stable_heading = Mock(side_effect=lambda previous: pose())
        effects = iter(effects or [])
        def move(controller, dx, dy):
            self.assertEqual(dy, 0)
            state.heading = (state.heading+dx/12*next(effects, 1)) % 360
            return True
        return navigator, pose, move

    def test_large_turn_uses_complete_calibrated_displacement_across_north(self):
        navigator, pose, move = self.navigator(340)
        with patch("navigation.controller.relative_camera", side_effect=move) as camera:
            result = navigator.turn(100, pose())
        # Stationary turns clamp each camera pulse to 90 degrees (1080 px at 12 px/deg).
        self.assertEqual([call.args for call in camera.call_args_list],
                         [(navigator.inputs.controller, 1080, 0),
                          (navigator.inputs.controller, 360, 0)])
        self.assertAlmostEqual(result.heading, 100)
        navigator.motion.stop.assert_called_once()

    def test_small_turn_applies_full_correction_and_verifies_heading(self):
        navigator, pose, move = self.navigator(0)
        with patch("navigation.controller.relative_camera", side_effect=move) as camera:
            result = navigator.turn(35, pose())
        camera.assert_called_once_with(navigator.inputs.controller, 420, 0)
        self.assertAlmostEqual(result.heading, 35)
        navigator.motion.stop.assert_not_called()
        navigator.observe.assert_called_once()

    def test_incomplete_small_turn_stops_and_corrects_before_returning(self):
        navigator, pose, move = self.navigator(0, [.5, 1])
        with patch("navigation.controller.relative_camera", side_effect=move) as camera:
            result = navigator.turn(20, pose())
        self.assertEqual([call.args[1] for call in camera.call_args_list], [240, 120])
        self.assertAlmostEqual(result.heading, 20)
        navigator.motion.stop.assert_called_once()

    def test_stationary_catch_uses_three_degree_tolerance_and_stops_on_no_response(self):
        navigator, pose, move = self.navigator(0, [0, 0, 0])
        with patch("navigation.controller.relative_camera", side_effect=move):
            with self.assertRaisesRegex(NavigationError, "没有响应"):
                navigator.turn(4, pose(), stationary=True, tolerance=3)
        navigator.inputs.release.assert_called_once()

    def test_stop_prevents_camera_submission(self):
        navigator, pose, move = self.navigator(0)
        navigator.inputs.check.side_effect = NavigationError("已停止")
        with patch("navigation.controller.relative_camera") as camera:
            with self.assertRaises(NavigationError):
                navigator.turn(90, pose())
        camera.assert_not_called()


class CollectionTests(unittest.TestCase):
    def plant_actions(self, remaining=5):
        resource = Path(__file__).resolve().parents[1] / "resource"
        card = SimpleNamespace(rule=SimpleNamespace(executor="plant"), remaining=remaining)
        return RouteActions(Mock(stopped=False), resource, load_route(resource, "zhaoxi_plant"),
                            "zhaoxi", card, Mock(), Mock())

    def test_lamp_flower_completes_quota_after_four_star_grasses(self):
        actions = self.plant_actions()
        actions.count = 4
        actions.notification = Mock(return_value="路灯花×1\n路灯花精粹×1\n采集心得×10")
        self.assertTrue(actions.obtained("", interaction=True))
        self.assertEqual(actions.count, 5)
        self.assertTrue(actions.complete())
        self.assertEqual(actions.event.call_args.args[0]["material"], "路灯花")

    def test_both_plants_count_but_byproducts_and_other_items_do_not(self):
        actions = self.plant_actions()
        actions.notification = Mock(return_value="星荧草×1\n路灯花×1\n路灯花种子×1\n星荧草精粹×1\n噗灵×10")
        self.assertTrue(actions.obtained("", interaction=True))
        self.assertEqual(actions.count, 2)
        self.assertFalse(actions.complete())

    def test_repeated_passive_notice_does_not_count_twice(self):
        actions = self.plant_actions()
        actions.notification = Mock(return_value="路灯花×1")
        self.assertTrue(actions.obtained("", single=True))
        self.assertFalse(actions.obtained("", single=True))
        self.assertEqual(actions.count, 1)

    def test_each_plant_point_waits_two_seconds_then_one(self):
        actions = RouteActions.__new__(RouteActions)
        actions.count, actions.quota = 0, None
        actions.rt = Mock(stopped=False)
        actions.rt.ui.wait_pickup.side_effect = [True, False]
        actions.notification, actions.obtained = Mock(), Mock()
        actions.collect()
        self.assertEqual([call.args[0] for call in actions.rt.ui.wait_pickup.call_args_list], [2, 1])

    def test_insect_reuses_route_calibration_and_never_walks_after_failed_turn(self):
        for fail in (False, True):
            actions = Mock(count=0, navigator=SimpleNamespace(turn_ratio=12, current_index=0))
            actions.rt.stopped = False
            actions.rt.foreground_task.return_value = nullcontext()
            actions.rt.game_keys.get.return_value = SimpleNamespace(kind="mouse", code=1)
            actions.rt.game_keys.movement.return_value = {}
            insect = Insect(actions)
            insect.track = Mock(return_value=True)
            insect.active = Mock(side_effect=[False, True, True])
            insect.degree = Mock(return_value=90)
            def obtained(*args, **kwargs):
                actions.count += 1
            actions.obtained.side_effect = obtained
            navigator, motion = Mock(), Mock()
            def turn(*args, **kwargs):
                if fail:
                    raise NavigationError("没有对准")
                navigator.turn_ratio = 12.5
            navigator.turn.side_effect = turn
            with patch("navigation.insect.create_navigator", return_value=navigator), \
                    patch("navigation.insect.Motion", return_value=motion):
                if fail:
                    with self.assertRaises(NavigationError):
                        insect.catch(1)
                    motion.forward.assert_not_called()
                else:
                    self.assertTrue(insect.catch(1))
                    motion.forward.assert_called_once_with(.35)
            navigator.turn.assert_called_once_with(90, actions.teleporter.locator.locate.return_value,
                                                   stationary=True, tolerance=3)
            self.assertEqual(actions.navigator.turn_ratio, 12 if fail else 12.5)
            motion.close.assert_called_once()


class SceneInputTests(unittest.TestCase):
    def test_scene_click_preserves_cursor_and_other_held_inputs(self):
        for button in range(5):
            inputs = ForegroundInput.__new__(ForegroundInput)
            inputs.controller, inputs.user32 = Mock(), Mock()
            inputs.check, inputs.wait = Mock(), Mock()
            inputs.foreground = Mock(return_value=True)
            other = 4 if button != 4 else 2
            inputs.buttons, inputs.held = {other}, {87}
            inputs.controller.post_touch_up.return_value.wait.return_value.succeeded = True
            with patch("navigation.controller.send_mouse", return_value=True) as send:
                self.assertTrue(inputs.click_mouse(button))
            flags = {0: 0x0002, 1: 0x0008, 2: 0x0020, 3: 0x0080, 4: 0x0080}
            send.assert_called_once_with(inputs.user32, flags[button], data=button-2 if button >= 3 else 0)
            inputs.controller.post_touch_up.assert_called_once_with(button)
            inputs.controller.post_touch_down.assert_not_called()
            inputs.controller.post_touch_move.assert_not_called()
            inputs.controller.post_click.assert_not_called()
            inputs.controller.post_key_up.assert_not_called()
            self.assertEqual(inputs.buttons, {other})
            self.assertEqual(inputs.held, {87})

    def test_scene_click_releases_after_interruption_without_stealing_focus(self):
        inputs = ForegroundInput.__new__(ForegroundInput)
        inputs.controller, inputs.user32 = Mock(), Mock()
        inputs.check, inputs.wait = Mock(), Mock(side_effect=NavigationError("已停止"))
        inputs.foreground = Mock(return_value=False)
        inputs.buttons, inputs.held = set(), {87}
        with patch("navigation.controller.send_mouse", return_value=True):
            with self.assertRaises(NavigationError):
                inputs.click_mouse(0)
        inputs.user32.mouse_event.assert_called_once_with(0x0004, 0, 0, 0, 0)
        inputs.controller.post_touch_up.assert_not_called()
        self.assertEqual(inputs.buttons, set())
        self.assertEqual(inputs.held, {87})

    def test_failed_scene_click_down_is_released_with_fallback(self):
        inputs = ForegroundInput.__new__(ForegroundInput)
        inputs.controller, inputs.user32, inputs.check = Mock(), Mock(), Mock()
        inputs.foreground = Mock(return_value=True)
        inputs.buttons = set()
        inputs.controller.post_touch_up.return_value.wait.return_value.succeeded = False
        with patch("navigation.controller.send_mouse", return_value=False):
            with self.assertRaises(NavigationError):
                inputs.click_mouse(1)
        inputs.controller.post_touch_up.assert_called_once_with(1)
        inputs.user32.mouse_event.assert_called_once_with(0x0010, 0, 0, 0, 0)
        self.assertEqual(inputs.buttons, set())

    def test_scene_button_does_not_relocate_cursor_and_failed_down_is_tracked(self):
        for succeeded in (True, False):
            inputs = ForegroundInput.__new__(ForegroundInput)
            inputs.controller, inputs.user32, inputs.check = Mock(), Mock(), Mock()
            inputs.buttons = set()
            with patch("navigation.controller.send_mouse", return_value=succeeded) as send:
                if succeeded:
                    inputs.mouse_down(1)
                else:
                    with self.assertRaises(NavigationError):
                        inputs.mouse_down(1)
            send.assert_called_once_with(inputs.user32, 0x0008, data=0)
            inputs.controller.post_touch_down.assert_not_called()
            self.assertEqual(inputs.buttons, {1})

    def test_relative_motion_accepts_full_turn_but_keeps_vertical_bound_and_focus_guard(self):
        controller = Mock()
        controller.post_relative_move.return_value.wait.return_value.succeeded = True
        with patch("navigation.controller.ForegroundInput") as adapter:
            adapter.return_value.foreground.return_value = True
            self.assertTrue(relative_camera(controller, 1440, 0))
            self.assertFalse(relative_camera(controller, 1440, 301))
            adapter.return_value.foreground.return_value = False
            self.assertFalse(relative_camera(controller, 1440, 0))
        controller.post_relative_move.assert_called_once_with(1440, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
