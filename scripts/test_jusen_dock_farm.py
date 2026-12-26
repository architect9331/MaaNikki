"""Offline farming regressions. Run with python -B scripts/test_jusen_dock_farm.py."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch, call
import sys
import math
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from daily import dragonbone as db
from daily import jusen_dock_farm as farm
from daily import modal_handlers
from game_keys import parse_key
from navigation.models import NavigationError


class FarmingTests(unittest.TestCase):
    def setUp(self):
        context = Mock()
        context.tasker.stopping = False
        self.rt = rt = farm.JusenDockFarmRun(context)
        for name in ("ui", "log", "pause", "main", "game_keys", "_sync_bling_balance",
                     "_flush_adventure_report", "_wait_and_poll_toasts", "_run_batch_reset",
                     "_run_approach_route", "_execute_combat_burst", "_hold_binding",
                     "_enter_jihua_realm", "_exit_jihua_to_camp", "_recover_camp_position"):
            setattr(rt, name, Mock())
        rt.background_mode = lambda: False
        rt.recognize = Mock(return_value=SimpleNamespace(hit=True))
        rt._inspect_drops_and_caps = Mock()
        self.pose = SimpleNamespace(x=3768.12, y=9573.38, heading=359, heading_confidence=0.9)
        rt._locate_camp = Mock(return_value=self.pose)
        rt.capture = Mock(return_value=object())
        self.ready = self.enterContext(patch.object(farm, "burst_ready", return_value=True))
        rt.hit = Mock(return_value=True)
        self.enterContext(patch.object(farm, "reference_frame", side_effect=lambda frame: frame))
        locator = Mock()
        rt._miraland_locator = Mock(return_value=locator)
        locator.camera_heading.side_effect = lambda *args: (self.pose.heading, self.pose.heading_confidence)
        for name in ("ForegroundInput", "focus_game", "inputs_allowed", "logs_dir", "write_json"):
            self.enterContext(patch.object(farm, name))

    def test_dragon_restores_heading_and_skips_goddess_actions(self):
        def refresh(rt):
            self.pose.heading = 69

        def rotate(controller, dx, dy):
            self.assertEqual((dx, dy), (-875, 0))
            self.pose.heading = 1
            return True

        with patch.object(farm, "refresh_monsters", refresh), patch.object(farm, "relative_camera", rotate):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 2, "batch_size": 1}))
        self.assertEqual(self.rt._hold_binding.call_args_list,
                         [call(farm.ForegroundInput.return_value, parse_key(key), 0.12) for key in ("Ctrl", "R")] * 3)
        for method in (self.rt._run_approach_route, self.rt._run_batch_reset,
                       self.rt._enter_jihua_realm, self.rt._execute_combat_burst):
            method.assert_not_called()

    def test_delayed_loading_interrupts_transient_world_hud(self):
        rt = self.rt
        rt._locate_camp.side_effect = [self.pose, self.pose] + [None] * 12 + [self.pose] * 3
        rt._wait_dragon_return()
        self.assertEqual(rt.pause.call_args_list[0], call(3.0))
        self.assertEqual(rt.capture.call_count, 17)
        rt._hold_binding.assert_not_called()

    def test_loading_timeout_never_casts(self):
        rt = self.rt
        rt.hit.return_value = False
        rt._locate_camp.return_value = None
        with patch.object(farm, "time") as clock, patch.object(farm, "refresh_monsters"), \
             patch.object(rt, "_align_dragon") as align:
            clock.monotonic.side_effect = [0, 3, 10, 61]
            with self.assertRaisesRegex(NavigationError, "读图"):
                rt._dragon_round(Mock(), {"initial_heading": 58})
        align.assert_called_once()
        rt._hold_binding.assert_not_called()

    def test_stop_during_loading_does_not_move_or_cast(self):
        rt = self.rt
        rt.pause.side_effect = lambda seconds: setattr(rt, "navigation_halted", True)
        with patch.object(farm, "refresh_monsters"), patch.object(rt, "_align_dragon") as align:
            rt._dragon_round(Mock(), {"initial_heading": 58})
        align.assert_called_once()
        rt.capture.assert_not_called()
        rt._hold_binding.assert_not_called()

    def test_far_from_dragon_point_routes_before_heading_and_combat(self):
        self.rt._locate_camp.side_effect = [None] + [self.pose] * 16
        with patch.object(farm, "refresh_monsters"):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 1}))
        self.rt._run_approach_route.assert_called_once_with("jusen_dock_dragonbone")
        self.assertEqual(self.rt._hold_binding.call_count, 4)

    def test_failed_route_never_enters_contest(self):
        self.rt._locate_camp.return_value = None
        self.rt._run_approach_route.return_value = False
        with patch.object(farm, "refresh_monsters") as refresh:
            self.assertFalse(self.rt.run({"suit": "dragonbone", "rounds": 1}))
        refresh.assert_not_called()
        self.rt._hold_binding.assert_not_called()

    def test_contest_return_faces_in_place_despite_drift(self):
        self.ready.return_value = False
        self.pose.x += 5.0
        events = []

        def refresh(rt):
            events.append("enter")
            self.pose.x, self.pose.y = 3766.32, 9571.88

        def click(button):
            events.append("click")
            self.pose.x, self.pose.y = 3765.47, 9571.52

        def locate(x, y, *, max_radius_px, **kwargs):
            if math.dist((self.pose.x, self.pose.y), (x, y)) <= max_radius_px:
                return self.pose
            return None

        self.rt._locate_camp.side_effect = locate
        self.rt._nudge_to_point = Mock()
        farm.ForegroundInput.return_value.mouse_up.side_effect = click
        self.rt._hold_binding.side_effect = lambda _, key, seconds: events.append(key.code)
        with patch.object(farm, "refresh_monsters", refresh):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 2}))
        self.assertEqual(events, ["enter", "click", 17, 82, "enter", "click", 17, 82])

        self.rt._nudge_to_point.assert_not_called()

    def test_large_drift_never_uses_movement_keys(self):
        self.rt._nudge_to_point = Mock()
        self.pose.x += 6
        with patch.object(farm, "refresh_monsters"):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 2, "navigate": False}))
        self.rt._nudge_to_point.assert_not_called()
        self.assertEqual(farm.ForegroundInput.return_value.mouse_down.call_count, 3)

    def test_recorded_post_turn_jitter_keeps_heading_check(self):
        def locate(*args, max_radius_px, **kwargs):
            distance = math.dist((self.pose.x, self.pose.y), farm.DRAGON_SPOTS["recorded"].point)
            return self.pose if distance <= max_radius_px else None

        def rotate(*args):
            self.pose.x, self.pose.y = 3769.47, 9572.98
            self.pose.heading = 59.1
            return True

        self.rt._locate_camp.side_effect = locate
        self.pose.heading = 122.6
        with patch.object(farm, "relative_camera", rotate):
            self.rt._align_dragon(Mock(), 59.1)

    def test_post_turn_checks_angle_and_position(self):
        with patch.object(self.rt, "_face_monsters", return_value=True):
            with self.assertRaisesRegex(farm.NavigationError, "镜头方向"):
                self.rt._align_dragon(Mock(), 59.1)
            self.rt._locate_camp.side_effect = [None] * 5
            with self.assertRaisesRegex(farm.NavigationError, "站位未通过复核"):
                self.rt._align_dragon(Mock(), self.pose.heading)

    def test_camera_failure_aborts_cast(self):
        with patch.object(farm, "refresh_monsters", lambda rt: setattr(self.pose, "heading", 90)), \
             patch.object(farm, "relative_camera", return_value=False):
            self.assertFalse(self.rt.run({"suit": "dragonbone", "rounds": 1}))
        self.assertEqual([c.args[1].code for c in self.rt._hold_binding.call_args_list], [17, 82])

    def test_cap_before_r_does_not_require_banner(self):
        def cap(inputs, duration, stats, **kwargs):
            stats["bling_capped"] = True

        self.rt._wait_and_poll_toasts.side_effect = cap
        with patch.object(farm, "refresh_monsters") as refresh, \
             patch.object(farm, "spirit_visible", return_value=False) as banner:
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 3}))
        refresh.assert_not_called()
        banner.assert_not_called()
        self.assertEqual([c.args[1].code for c in self.rt._hold_binding.call_args_list], [17, 82])
        result = farm.write_json.call_args.args[1]
        self.assertEqual((result["stop_reason"], result["completed_rounds"]), ("daily_cap_reached", 0))

    def test_both_cap_keeps_waiting_when_only_bling_is_capped(self):
        def cap(inputs, duration, stats, **kwargs):
            stats["bling_capped"] = True

        self.rt._wait_and_poll_toasts.side_effect = cap
        with patch.object(farm, "refresh_monsters") as refresh, \
             patch.object(farm, "spirit_visible", return_value=True) as banner:
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 2, "stop_mode": "both_cap"}))
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual(banner.call_count, 3)

    def test_cap_during_banner_wait_counts_round_without_timeout(self):
        def inspect(frame, stats, **kwargs):
            stats["bling_capped"] = True
            if self.rt._inspect_drops_and_caps.call_count == 2:
                stats["thread_capped"] = True

        self.rt._inspect_drops_and_caps.side_effect = inspect
        with patch.object(farm, "refresh_monsters") as refresh, patch.object(farm, "time") as clock, \
             patch.object(self.rt, "_wait_dragon_return"), patch.object(farm, "spirit_visible", return_value=False):
            clock.monotonic.side_effect = range(100)
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 3, "stop_mode": "both_cap"}))
        self.assertEqual(self.rt._inspect_drops_and_caps.call_count, 2)
        refresh.assert_not_called()
        result = farm.write_json.call_args.args[1]
        self.assertEqual((result["stop_reason"], result["completed_rounds"]), ("daily_cap_reached", 0))

    def test_rounds_only_still_requires_banner_despite_cap(self):
        def cap(inputs, duration, stats, **kwargs):
            stats["generic_capped"] = True

        self.rt._wait_and_poll_toasts.side_effect = cap
        with patch.object(farm, "refresh_monsters") as refresh, patch.object(farm, "time") as clock, \
             patch.object(self.rt, "_wait_dragon_return"), patch.object(farm, "spirit_visible", return_value=False):
            clock.monotonic.side_effect = range(100)
            self.assertFalse(self.rt.run({"suit": "dragonbone", "rounds": 3, "stop_mode": "rounds_only"}))
        refresh.assert_not_called()
        self.assertIn("心向万灵", farm.write_json.call_args.args[1]["stop_reason"])

    def test_unreliable_start_does_not_change_plan_or_open_calendar(self):
        self.pose.heading_confidence = 0.1
        self.assertFalse(self.rt.run({"suit": "dragonbone", "ability_plan": 1, "rounds": 1}))
        self.rt.ui.ability_page.assert_not_called()
        self.rt.ui.calendar.assert_not_called()
        self.rt._hold_binding.assert_not_called()

    def test_shadow_checks_element_only_after_route_and_camp_confirmation(self):
        rt = self.rt
        events = []
        camp = SimpleNamespace(x=farm.CAMP_FIGHT_X, y=farm.CAMP_FIGHT_Y)
        def locate(**kwargs):
            events.append("locate")
            return camp if "route" in events else None

        rt._locate_camp.side_effect = locate
        rt._run_approach_route.side_effect = lambda name: events.append("route") or True
        rt._enter_jihua_realm.side_effect = lambda: events.append("realm") or "entered"
        rt._execute_shadow_charge = Mock()
        with patch.object(rt, "_apply_plan"), patch.object(
            farm.shadow_staff, "ensure_element", side_effect=lambda *args: events.append("element")
        ):
            self.assertTrue(rt.run({"suit": "shadow", "rounds": 1}))
        self.assertEqual(events, ["locate", "route", "locate", "element", "realm"])

    def test_shadow_missing_camp_never_switches_element(self):
        self.rt._locate_camp.return_value = None
        with patch.object(self.rt, "_apply_plan"), patch.object(farm.shadow_staff, "ensure_element") as check:
            for navigate in (True, False):
                self.assertFalse(self.rt.run({"suit": "shadow", "rounds": 1, "navigate": navigate}))
        check.assert_not_called()
        self.rt._hold_binding.assert_not_called()

    def test_shadow_nonfinite_score_does_not_switch_element(self):
        self.rt.capture.return_value = np.zeros((720, 1280, 3), dtype=np.uint8)
        for value in (np.nan, np.inf, -np.inf):
            with patch.object(farm.shadow_staff.cv2, "matchTemplate", return_value=np.array([[value]])):
                with self.assertRaisesRegex(NavigationError, "稳定识别"):
                    farm.shadow_staff.ensure_element(self.rt, Mock(), parse_key("E"))
        self.rt._hold_binding.assert_not_called()

    def test_shadow_tinted_strokes_and_flat_background(self):
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        icon = frame[468:496, 1174:1202]
        for color in ((200, 214, 230), (196, 225, 207)):
            frame[:] = color
            self.assertLess(farm.shadow_staff.element_score(frame), 0.60)
            frame[:] = (55, 110, 105)
            icon[farm.shadow_staff._ELEMENT > 0] = color
            self.assertGreaterEqual(farm.shadow_staff.element_score(frame), 0.60)

    def test_shadow_staff_missing_box_then_right_edge_reuses_frame(self):
        rt = self.rt
        frames = [object(), object(), object()]
        rt.capture.side_effect = frames
        rt.recognize.side_effect = [SimpleNamespace(hit=True), SimpleNamespace(hit=True, box=None),
                                    SimpleNamespace(hit=True, box=[1250, 200, 12, 20]),
                                    SimpleNamespace(hit=True), SimpleNamespace(hit=True)]
        farm.shadow_staff.select_staff(rt)
        checks = rt.recognize.call_args_list
        self.assertEqual(checks[-2].args[1]["roi"], [1221, 176, 59, 23])
        self.assertIs(checks[-1].kwargs["image"], frames[-1])
        self.assertEqual(rt.capture.call_count, 3)

    def test_shadow_charges_once_per_realm_and_rechecks_element(self):
        self.rt._nudge_to_point = Mock()
        self.rt._face_monsters = Mock(return_value=True)
        self.rt._enter_jihua_realm.return_value = "entered"
        self.rt.game_keys.get.return_value = parse_key("Q")
        actions = Mock()
        actions.attach_mock(self.rt._hold_binding, "key")
        actions.attach_mock(farm.ForegroundInput.return_value.hold, "hold")
        with patch.object(farm.shadow_staff, "select_staff") as select, \
             patch.object(farm.shadow_staff, "element_score", return_value=.92) as score:
            self.assertTrue(self.rt.run({"suit": "shadow", "rounds": 2, "batch_size": 1}))
        select.assert_called_once_with(self.rt)
        self.rt.ui.asset.assert_called_once_with("ButtonAbilitySave", image=self.rt.capture.return_value)
        self.rt.ui.click_box.assert_called_once_with(self.rt.ui.asset.return_value,
                                                     focus_generation=self.rt._focus_generation)
        self.assertEqual(score.call_count, 6)
        self.assertEqual(self.rt._exit_jihua_to_camp.call_count, 2)
        self.assertEqual(actions.mock_calls, [
            call.key(farm.ForegroundInput.return_value, parse_key("Q"), 1.0),
            call.hold("attack", 2.5, restore=False),
            call.hold("attack", 2.5, restore=False),
        ])
        self.rt._execute_combat_burst.assert_not_called()
        self.rt._run_batch_reset.assert_called_once()

    def test_shadow_custom_charge_and_plan(self):
        self.rt._nudge_to_point = Mock()
        self.rt._face_monsters = Mock(return_value=True)
        self.rt._enter_jihua_realm.return_value = "entered"
        with patch.object(farm, "Ability") as helper, patch.object(farm.shadow_staff, "select_staff"), \
             patch.object(farm.shadow_staff, "element_score", side_effect=[.2, .2, .9, .9, .9, .9]):
            self.assertTrue(self.rt.run({"suit": "shadow", "ability_plan": 4, "charge_ms": 2851, "q_key": "F", "rounds": 1}))
        helper.return_value.change_plan.assert_called_once_with(4)
        inputs = farm.ForegroundInput.return_value
        self.assertEqual(self.rt._hold_binding.call_args_list, [
            call(inputs, parse_key("E"), .1), call(inputs, parse_key("F"), 1.0),
        ])
        inputs.hold.assert_called_once_with("attack", 2.851, restore=False)

    def test_shadow_changed_plan_before_save_aborts(self):
        with patch.object(farm, "Ability") as helper, patch.object(farm.shadow_staff, "select_staff"):
            helper.return_value.plan_selected.side_effect = [True, False]
            self.assertFalse(self.rt.run({"suit": "shadow", "ability_plan": 4, "rounds": 1}))
        self.rt.ui.click_box.assert_not_called()
        self.rt.ui.click_asset.assert_not_called()
        self.rt._enter_jihua_realm.assert_not_called()

    def test_shadow_current_plan_lost_staff_before_save_aborts(self):
        with patch.object(farm.shadow_staff, "select_staff"), \
             patch.object(farm.shadow_staff, "staff_selected", return_value=False):
            self.assertFalse(self.rt.run({"suit": "shadow", "rounds": 1}))
        self.rt.ui.click_box.assert_not_called()
        self.rt.ui.click_asset.assert_not_called()

    def test_shadow_element_requires_two_observations_after_focus_change(self):
        inputs = Mock(generation=0)

        def score(frame):
            inputs.generation = int(self.rt.capture.call_count > 1)
            return .9

        with patch.object(farm.shadow_staff, "element_score", side_effect=score):
            farm.shadow_staff.ensure_element(self.rt, inputs, parse_key("E"))
        self.assertEqual(self.rt.capture.call_count, 4)
        self.rt._hold_binding.assert_not_called()

    def test_shadow_missing_staff_never_saves(self):
        self.rt.recognize.side_effect = lambda node, fields, image: SimpleNamespace(
            hit=fields["expected"] == "^漂浮$")
        self.assertFalse(self.rt.run({"suit": "shadow", "rounds": 1}))
        self.rt.ui.click_box.assert_called_once_with([152, 304], focus_generation=self.rt._focus_generation)
        self.rt.ui.click_asset.assert_not_called()
        self.rt._enter_jihua_realm.assert_not_called()

    def test_shadow_staff_click_follows_right_label(self):
        self.rt.recognize.side_effect = lambda node, fields, image: SimpleNamespace(
            hit=fields["expected"] != "^已配置$", box=[980, 193, 34, 20])
        self.rt.ui.wait_page.side_effect = lambda check: check()
        farm.shadow_staff.select_staff(self.rt)
        self.assertEqual([c.args[0] for c in self.rt.ui.click_box.call_args_list], [[152, 304], [997, 155]])

    def test_shadow_missing_world_never_presses_e(self):
        self.rt.hit.return_value = False
        with self.assertRaises(NavigationError):
            farm.shadow_staff.ensure_element(self.rt, Mock(), parse_key("E"))
        self.rt._hold_binding.assert_not_called()

    def test_shadow_wrong_heading_prevents_charge(self):
        self.rt._face_monsters = Mock(return_value=False)
        inputs = Mock()
        with patch.object(farm.shadow_staff, "element_score", return_value=.9), self.assertRaises(NavigationError):
            self.rt._execute_shadow_charge(inputs, parse_key("E"), parse_key("Q"), 2500, {"completed_rounds": 0})
        self.rt._hold_binding.assert_not_called()
        inputs.hold.assert_not_called()

    def test_shadow_interrupted_first_q_prevents_charge(self):
        self.rt._face_monsters = Mock(return_value=True)
        inputs = Mock(generation=0)
        self.rt._hold_binding.side_effect = lambda *_: setattr(inputs, "generation", 1)
        with patch.object(farm.shadow_staff, "element_score", return_value=.9), self.assertRaises(NavigationError):
            self.rt._execute_shadow_charge(inputs, parse_key("E"), parse_key("Q"), 2500, {"completed_rounds": 0})
        self.rt._hold_binding.assert_called_once_with(inputs, parse_key("Q"), 1.0)
        inputs.hold.assert_not_called()

    def test_shadow_element_mismatch_is_bounded(self):
        with patch.object(farm.shadow_staff, "select_staff"), \
             patch.object(farm.shadow_staff, "element_score", return_value=.2):
            self.assertFalse(self.rt.run({"suit": "shadow", "rounds": 1}))
        self.assertEqual(self.rt._hold_binding.call_count, 6)
        self.rt._enter_jihua_realm.assert_not_called()

    def test_shadow_invalid_duration_stops_before_input(self):
        for value in (99, 8001, 2.88, "2880", True):
            self.assertFalse(self.rt.run({"suit": "shadow", "charge_ms": value}))
        self.rt.ui.ability_page.assert_not_called()

    def test_default_goddess(self):
        self.rt._nudge_to_point = Mock()
        self.rt._enter_jihua_realm.return_value = "entered"
        self.assertTrue(self.rt.run({"rounds": 1}))
        self.rt._execute_combat_burst.assert_called_once()
        self.rt.ui.ability_page.assert_not_called()

    def test_save_selected_plan_once(self):
        with patch.object(farm, "Ability") as helper, patch.object(farm, "refresh_monsters"):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "ability_plan": 2, "rounds": 2}))
        helper.return_value.change_plan.assert_called_once_with(2)
        self.rt.ui.click_asset.assert_called_once_with("ButtonAbilitySave")

    def test_wrong_dialog_is_never_confirmed(self):
        rt = Mock(stopped=False, _focus_generation=0)
        rt.recognize.side_effect = lambda node, fields, image: SimpleNamespace(
            hit=fields["roi"] == db.CONFIRM[1])
        with patch.object(db, "time") as clock:
            clock.monotonic.side_effect = [0, 1, 15]
            with self.assertRaises(NavigationError):
                db._click(rt, db.CONFIRM, guard=db.SETTLE)
        rt.ui.click_box.assert_not_called()

    def test_recorded_spot_accepts_observed_menu_jitter(self):
        self.pose.x, self.pose.y = 3767.97, 9574.08
        self.pose.heading = 37.94
        self.rt._nudge_to_point = Mock()
        with patch.object(farm, "refresh_monsters"), patch.object(farm, "relative_camera") as rotate:
            self.assertTrue(self.rt.run({"suit": "dragonbone", "dragon_spot": "recorded", "rounds": 1}))
        rotate.assert_not_called()
        self.rt._nudge_to_point.assert_not_called()
        self.assertEqual(self.rt._hold_binding.call_count, 4)

    def test_optional_goddess_route_and_bearing(self):
        from daily.route_test import test_document
        spot = farm.DRAGON_SPOTS["camp"]
        model, _ = test_document(farm.RESOURCE, {"route": spot.route, "mode": "full"})
        last = model.points[-1]
        self.assertEqual((last.x, last.y), spot.point)
        self.assertEqual(spot.bearing, farm.MONSTER_BEARING_DEG)
        self.assertEqual(spot.verify_radius, farm.ANCHOR_ARRIVE_RADIUS_PX)
        self.pose.x, self.pose.y = spot.point
        self.pose.heading = 145.0
        def face(inputs, bearing, **kwargs):
            self.pose.heading = bearing
            return spot.verify_radius

        with patch.object(farm, "refresh_monsters"), patch.object(self.rt, "_align_dragon", side_effect=face) as align:
            self.assertTrue(self.rt.run({"suit": "dragonbone", "dragon_spot": "camp", "rounds": 1}))
        align.assert_called_with(farm.ForegroundInput.return_value, farm.MONSTER_BEARING_DEG)

    def test_recorded_route_matches_combat_anchor(self):
        from daily.route_test import test_document
        model, _ = test_document(farm.RESOURCE, {"route": farm.DRAGON_SPOTS["recorded"].route, "mode": "full"})
        self.assertEqual(model.document["teleport"]["name"], "巨森码头")
        self.assertEqual(len(model.points), 10)
        last = model.points[-1]
        self.assertEqual((last.x, last.y, last.radius), (*farm.DRAGON_SPOTS["recorded"].point, 0.6))

    def test_focus_change_during_click_requires_new_dialog_check(self):
        rt = Mock(stopped=False, _focus_generation=4)
        rt.capture.side_effect = [[db.CONFIRM, db.SETTLE], [db.CONFIRM, db.START], [db.CONFIRM, db.SETTLE]]

        def guarded_click(target, *, focus_generation):
            if focus_generation == 4:
                rt._focus_generation = 5
                raise db.ForegroundChanged()
            self.assertEqual(rt.capture.call_count, 3)
            return True

        rt.ui.click_box.side_effect = guarded_click
        with patch.object(db, "_visible", side_effect=lambda rt, frame, label: label in frame):
            db._click(rt, db.CONFIRM, guard=db.SETTLE)
        self.assertEqual(rt.ui.click_box.call_args_list, [
            call(db.CONFIRM[1], focus_generation=4), call(db.CONFIRM[1], focus_generation=5)])
        rt.invalidate_frame.assert_called_once()

    def test_focus_change_during_ocr_discards_old_panel(self):
        rt = Mock(stopped=False, _focus_generation=1)
        rt.capture.side_effect = [db.CONTEST, db.CROWN, db.CONTEST, db.CONTEST_PAGE]

        def visible(rt, frame, label):
            if rt.capture.call_count == 1:
                rt._focus_generation = 2
            return frame == label

        with patch.object(db, "_visible", side_effect=visible):
            db._open_panel(rt, db.CONTEST, db.CONTEST_PAGE, db.CONTEST_TARGET)
        rt.ui.click_box.assert_called_once_with(db.CONTEST_TARGET, focus_generation=2)
        self.assertEqual(rt.capture.call_count, 4)

    def test_retry_only_while_still_on_mode_selection(self):
        rt = Mock(stopped=False, _focus_generation=0)
        rt.capture.side_effect = [db.CONTEST, db.CONTEST, db.CONTEST, db.CONTEST_PAGE]
        with patch.object(db, "_visible", side_effect=lambda rt, frame, label: frame == label), \
             patch.object(db, "time") as clock:
            clock.monotonic.side_effect = range(20)
            db._open_panel(rt, db.CONTEST, db.CONTEST_PAGE, db.CONTEST_TARGET)
        self.assertEqual(rt.ui.click_box.call_args_list, [call([946, 385], focus_generation=0)] * 2)

    def test_calendar_retry_when_crown_click_did_not_switch_pages(self):
        rt = Mock(stopped=False, _focus_generation=0)
        rt.capture.side_effect = [db.CROWN, db.CROWN, db.CROWN, db.CONTEST, db.CONTEST, db.CONTEST_PAGE]
        with patch.object(db, "_visible", side_effect=lambda rt, frame, label: frame == label), \
             patch.object(db, "time") as clock:
            clock.monotonic.side_effect = range(30)
            db._open_contest(rt)
        self.assertEqual(rt.ui.click_box.call_args_list,
                         [call(db.CROWN[1], focus_generation=0)] * 2 +
                         [call(db.CONTEST_TARGET, focus_generation=0)])

    def test_dragon_custom_key_labels_and_inputs(self):
        with patch.object(farm, "refresh_monsters"):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 1,
                                         "burst_key": "F2", "dragon_r_key": "T"}))
        self.assertEqual([c.args[1] for c in self.rt._hold_binding.call_args_list],
                         [parse_key("F2"), parse_key("T")] * 2)
        messages = [c.args[0] for c in self.rt.log.call_args_list]
        self.assertTrue(any("按 F2 释放" in message for message in messages))
        self.assertTrue(any("按 T，等待" in message for message in messages))

    def test_burst_ring_needs_blue_glow_and_white_rim(self):
        frame = np.zeros((720, 1280, 3), np.uint8)
        self.assertFalse(db.burst_ready(frame))
        y, x = np.ogrid[-20:20, -20:20]
        radius = np.hypot(x, y)
        icon = frame[649:689, 796:836]
        icon[(radius >= 14) & (radius < 17)] = (255, 240, 240)
        self.assertFalse(db.burst_ready(frame))
        icon[(radius >= 17) & (radius <= 19)] = (255, 160, 140)
        self.assertTrue(db.burst_ready(frame))
        icon[:20, :20] = 0
        self.assertFalse(db.burst_ready(frame))

    def test_single_ready_frame_skips_opening_only(self):
        self.ready.side_effect = [False, True, False, False]
        inputs = farm.ForegroundInput.return_value
        def refresh(rt):
            inputs.mouse_down.assert_not_called()
            rt._hold_binding.assert_not_called()
        with patch.object(farm, "refresh_monsters", refresh):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 1}))
        self.assertEqual(self.ready.call_count, 4)
        inputs.mouse_down.assert_called_once_with(0)
        self.assertEqual([c.args[1].code for c in self.rt._hold_binding.call_args_list], [17, 82])

    def test_burst_detection_only_runs_before_first_contest(self):
        self.ready.side_effect = [True, True]
        with patch.object(farm, "refresh_monsters") as refresh:
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 2}))
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual(self.ready.call_count, 2)
        self.assertEqual([c.args[1].code for c in self.rt._hold_binding.call_args_list], [17, 82] * 3)
        self.assertEqual(farm.write_json.call_args.args[1]["completed_rounds"], 2)

    def test_opening_after_plan_and_left_click_before_each_burst(self):
        events = []
        inputs = farm.ForegroundInput.return_value
        inputs.mouse_down.side_effect = lambda button: events.append(("down", button))
        inputs.mouse_up.side_effect = lambda button: events.append(("up", button))
        inputs.wait.side_effect = lambda seconds, **kw: events.append(seconds)
        self.rt._hold_binding.side_effect = lambda _, key, seconds: events.append(key.code)
        with patch.object(self.rt, "_apply_plan", lambda _, plan: events.append(("plan", plan))), \
             patch.object(farm, "refresh_monsters", lambda rt: events.append("calendar")):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "ability_plan": 2, "rounds": 1}))
        attack = [("down", 0), 0.2, ("up", 0), 17, 82]
        self.assertEqual(events, [("plan", 2)] + attack + ["calendar"] + attack)
        self.assertEqual(farm.write_json.call_args.args[1]["completed_rounds"], 1)

    def test_left_click_turning_camera_blocks_opening_burst(self):
        inputs = farm.ForegroundInput.return_value
        inputs.mouse_up.side_effect = lambda button: setattr(self.pose, "heading", 100)
        with patch.object(farm, "refresh_monsters") as refresh:
            self.assertFalse(self.rt.run({"suit": "dragonbone", "rounds": 1}))
        self.rt._hold_binding.assert_not_called()
        refresh.assert_not_called()
    def test_no_calendar_until_spirit_banner_after_r(self):
        events = []
        self.rt._hold_binding.side_effect = lambda inputs, key, seconds: events.append(key.code)
        def banner(rt, frame):
            events.append("scan")
            return events.count("scan") >= 2
        with patch.object(farm, "refresh_monsters", lambda rt: events.append("calendar")), \
             patch.object(farm, "spirit_visible", banner):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 2}))
        self.assertEqual(events, [17, 82, "scan", "scan", "calendar", 17, 82, "scan",
                                  "calendar", 17, 82, "scan"])

    def test_follow_key_waits_for_hud_after_burst_cutscene(self):
        self.ready.return_value = False
        events = []
        cutscene = [False] * 5 + [True, False] + [True] * 20

        def hold(inputs, key, seconds):
            events.append(key.code)
            if key.code == 17:
                self.rt.hit.side_effect = lambda *args, **kwargs: events.append("hud") or cutscene.pop(0)
            else:
                self.rt.hit.side_effect = None

        self.rt._hold_binding.side_effect = hold
        with patch.object(farm, "refresh_monsters"), patch.object(self.rt, "_wait_dragon_return"), \
             patch.object(farm, "spirit_visible", return_value=True):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 1}))
        self.assertEqual(events, [17] + ["hud"] * 9 + [82])

    def test_dragon_waits_for_burst_end_and_landing(self):
        self.ready.return_value = False
        rt, events = self.rt, []
        rt._hold_binding.side_effect = lambda inputs, key, seconds: events.append(key.code)
        waits = {farm.DRAGON_BURST_SETTLE_SECONDS: "settle", farm.DRAGON_LANDING_SECONDS: "land"}
        with patch.object(farm, "refresh_monsters", side_effect=lambda rt: events.append("calendar")), \
             patch.object(rt, "_wait_dragon_return"), patch.object(farm, "spirit_visible", return_value=True), \
             patch.object(rt, "_wait_and_poll_toasts",
                          side_effect=lambda inputs, seconds, *a, **k: events.append(waits.get(seconds))):
            self.assertTrue(rt.run({"suit": "dragonbone", "rounds": 2}))
        self.assertEqual([e for e in events if e], ["calendar", 17, "settle", 82, "land"] * 2)

    def test_missing_banner_stops_without_repeating_r_or_calendar(self):
        self.ready.side_effect = [False] * 4
        rt = self.rt
        with patch.object(farm, "refresh_monsters") as refresh, patch.object(farm, "time") as clock, \
             patch.object(rt, "_wait_dragon_return"), patch.object(farm, "spirit_visible", return_value=False):
            clock.monotonic.side_effect = range(0, 500, 3)
            self.assertFalse(rt.run({"suit": "dragonbone", "rounds": 3, "dragon_r_key": "T"}))
        refresh.assert_called_once()
        self.assertEqual([c.args[1].code for c in rt._hold_binding.call_args_list], [17, 84])
        self.assertIn("按 T 后", farm.write_json.call_args.args[1]["stop_reason"])

    def test_pause_retries_only_after_stable_arena(self):
        rt = Mock(stopped=False, _focus_generation=0)
        rt.capture.side_effect = [db.INTRO, None, db.ARENA, db.ARENA,
                                  db.ARENA, db.ARENA, db.ABANDON]
        with patch.object(db, "_visible", side_effect=lambda rt, frame, label: frame == label):
            db._open_pause_menu(rt)
        self.assertEqual(rt.key.call_args_list, [call("menu", 1.5), call("menu", 2.0), call("menu", 2.0)])

    def test_pause_already_visible_is_not_toggled(self):
        rt = Mock(stopped=False, _focus_generation=0)
        rt.capture.side_effect = [db.INTRO, db.CONTINUE]
        with patch.object(db, "_visible", side_effect=lambda rt, frame, label: frame == label):
            db._open_pause_menu(rt)
        rt.key.assert_called_once_with("menu", 1.5)

    def test_pause_unknown_frame_does_not_trigger_esc(self):
        rt = Mock(stopped=False, _focus_generation=0)
        with patch.object(db, "_wait"), patch.object(db, "_visible", return_value=False), \
             patch.object(db, "time") as clock:
            clock.monotonic.side_effect = [0, 1, 2, 16]
            with self.assertRaises(NavigationError):
                db._open_pause_menu(rt)
        rt.key.assert_called_once_with("menu", 1.5)

    def test_intro_page_ignoring_esc_is_retried(self):
        rt = Mock(stopped=False, _focus_generation=0)
        rt.capture.side_effect = [db.INTRO] * 5 + [db.ARENA, db.ARENA, db.ABANDON]
        with patch.object(db, "_visible", side_effect=lambda rt, frame, label: frame == label):
            db._open_pause_menu(rt)
        self.assertEqual(rt.key.call_args_list, [call("menu", 1.5)] * 5 + [call("menu", 2.0)])

    def test_intro_page_retries_are_bounded(self):
        rt = Mock(stopped=False, _focus_generation=0)
        rt.capture.return_value = db.INTRO
        with patch.object(db, "_visible", side_effect=lambda rt, frame, label: frame == label), \
             patch.object(db, "time") as clock:
            clock.monotonic.side_effect = range(100)
            with self.assertRaisesRegex(NavigationError, "入场说明"):
                db._open_pause_menu(rt)
        self.assertEqual(rt.key.call_count, 1 + db.INTRO_RETRIES)

    def _simulate(self, rt, screen):
        """Drive every wait loop from one clock. ``screen(now, dismissals)`` names the page."""
        now, dismissals = [0.0], []

        def advance(seconds=0.0, *args, **kwargs):
            now[0] += seconds
            return True

        def capture():
            advance(0.05)
            return screen(now[0], dismissals)

        def dismiss(*, box):
            dismissals.append(now[0])
            advance(1.0)
            return True

        clock = Mock()
        clock.monotonic.side_effect = lambda: now[0]
        for module in (farm, db, modal_handlers):
            self.enterContext(patch.object(module, "time", clock))
        rt.capture = Mock(side_effect=capture)
        rt.pause = Mock(side_effect=advance)
        rt.ui.network_notice_box = Mock(side_effect=lambda *, frame: [600, 440, 80, 30] if frame == "notice" else None)
        rt.ui.dismiss_network_notice = Mock(side_effect=dismiss)
        rt.ui.dismiss_reward = Mock(side_effect=lambda: dismiss(box=None) if screen(now[0], dismissals) == "reward"
                                    else None)
        rt.hit = Mock(side_effect=lambda node, image=None: (node, image) in {
            ("MaaNikki_MainDetected", "world"), ("MaaNikki_Jihua_PageReady", "page")})
        rt.click_template = Mock(return_value=True)
        rt._try_click_exit_modal = Mock(return_value=False)
        return dismissals

    def _enter(self, screen):
        dismissals = self._simulate(self.rt, screen)
        return farm.JusenDockFarmRun._enter_jihua_realm(self.rt), dismissals

    def test_notice_after_realm_loading_is_closed(self):
        state, closed = self._enter(
            lambda now, closed: "loading" if now < 6 else "world" if closed else "notice")
        self.assertEqual((state, len(closed)), ("entered", 1))

    def test_notice_over_overworld_is_not_taken_for_loading(self):
        # Teleport failed: the notice hides the HUD, but no loading screen was shown.
        state, closed = self._enter(lambda now, closed: "world" if closed else "notice")
        self.assertEqual((state, len(closed)), ("not_loaded", 1))

    def test_notice_over_realm_page_retries_the_click(self):
        state, closed = self._enter(lambda now, closed: (
            "notice" if not closed else "page" if self.rt.click_template.call_count < 2
            else "loading" if now < 12 else "world"))
        self.assertEqual((state, len(closed)), ("entered", 1))
        self.assertEqual(self.rt.click_template.call_count, 2)

    def test_notice_during_exit_loading(self):
        for loading, left in ((5, True), (0, False)):
            with self.subTest(left=left):
                closed = self._simulate(
                    self.rt, lambda now, closed: "loading" if now < loading else "world" if closed else "notice")
                self.assertIs(self.rt._wait_exit_loading_finish(0.0), left)
                self.assertEqual(len(closed), 1)

    def test_notice_that_cannot_be_closed_stops(self):
        self._simulate(self.rt, lambda now, closed: "notice")
        self.rt.ui.dismiss_network_notice = Mock(return_value=False)
        with self.assertRaisesRegex(NavigationError, "网络状况不佳"):
            farm.JusenDockFarmRun._enter_jihua_realm(self.rt)

    def test_notice_after_contest_is_closed_before_locating(self):
        closed = self._simulate(self.rt, lambda now, closed: "world" if closed else "notice")
        self.rt._locate_camp = Mock(side_effect=lambda *a, frame, **k: self.pose if frame == "world" else None)
        self.rt._wait_dragon_return()
        self.assertEqual(len(closed), 1)

    def test_notice_during_burst_is_closed_before_follow_key(self):
        closed = self._simulate(self.rt, lambda now, closed: "world" if closed else "notice")
        self.rt._wait_dragon_burst_end(Mock(), {}, [0.0])
        self.assertEqual(len(closed), 1)
        self.rt._wait_and_poll_toasts.assert_called_once()

    def test_late_reward_over_start_dialog_clicks_confirm_again(self):
        # Seen live: drops delayed by the network popped up over the dialog and swallowed the click.
        rt = Mock(stopped=False, _focus_generation=0)
        closed = self._simulate(rt, lambda now, closed: (
            "reward" if not closed else "dialog" if not rt.ui.click_box.called else db.INTRO))
        with patch.object(db, "_visible", side_effect=lambda rt, frame, label: (
                frame == label or frame == "dialog" and label in (db.CONFIRM, db.START))):
            db._wait(rt, db.INTRO, seconds=45, previous=(db.CONFIRM, db.START))
        self.assertEqual(len(closed), 1)
        rt.ui.click_box.assert_called_once_with(db.CONFIRM[1], focus_generation=0)

    def test_lost_click_is_repeated_only_while_button_remains(self):
        for screen, clicks in (("dialog", db.LOST_CLICK_RETRIES), ("loading", 0)):
            rt = Mock(stopped=False, _focus_generation=0)
            self._simulate(rt, lambda now, closed: screen)
            with self.subTest(screen=screen), patch.object(db, "_visible", side_effect=lambda rt, frame, label: (
                    frame == "dialog" and label in (db.CONFIRM, db.START))):
                with self.assertRaises(NavigationError):
                    db._wait(rt, db.INTRO, seconds=45, previous=(db.CONFIRM, db.START))
                self.assertEqual(rt.ui.click_box.call_count, clicks)

    def test_farm_loading_does_not_look_for_rewards(self):
        self._enter(lambda now, closed: "loading" if now < 6 else "world")
        self.rt.ui.dismiss_reward.assert_not_called()

    def test_notice_on_contest_pages_is_closed(self):
        def visible(rt, frame, label):
            return frame == label

        cases = (
            (lambda rt: db._wait(rt, db.SOLO), lambda now, closed: db.SOLO if closed else "notice"),
            (lambda rt: db._open_panel(rt, db.CONTEST, db.CONTEST_PAGE, db.CONTEST_TARGET),
             lambda now, closed: (db.CONTEST_PAGE if closed else "notice") if rt.ui.click_box.called else db.CONTEST),
            (db._open_pause_menu, lambda now, closed: (
                db.INTRO if not rt.key.called else "notice" if not closed
                else db.ARENA if rt.key.call_count < 2 else db.ABANDON)),
        )
        for action, screen in cases:
            rt = Mock(stopped=False, _focus_generation=0)
            closed = self._simulate(rt, screen)
            with self.subTest(action=action), patch.object(db, "_visible", side_effect=visible):
                action(rt)
                self.assertEqual(len(closed), 1)

    def test_settlement_waits_for_selector_before_final_escape(self):
        rt = Mock(stopped=False, _focus_generation=0)
        rt.capture.side_effect = [None, [db.SETTLE], [db.SOLO, db.CONTEST_PAGE]]
        with patch.object(db, "_click"), patch.object(db, "_open_contest"), \
             patch.object(db, "_open_pause_menu"), \
             patch.object(db, "_visible", side_effect=lambda rt, frame, label: label in frame):
            db.refresh_monsters(rt)
        self.assertEqual(rt.capture.call_count, 3)
        rt.key.assert_called_once_with("menu", 0.5)
        self.assertNotIn(call.capture(), rt.mock_calls[rt.mock_calls.index(call.key("menu", 0.5)):])

    def test_single_player_sequence_and_exit_after_settlement(self):
        rt = Mock(stopped=False, _focus_generation=0)
        with patch.object(db, "_visible", side_effect=lambda rt, frame, label: (
            label not in (db.CONTINUE, db.ABANDON, db.INTRO) or
            (label == db.INTRO and not rt.key.called) or
            (label != db.INTRO and rt.key.call_count == 2)
        )):
            db.refresh_monsters(rt)
        targets = [db.CROWN[1], [946, 385], db.ENTER[1], db.SOLO[1],
                   db.CONFIRM[1], db.ABANDON[1], db.CONFIRM[1]]
        self.assertEqual(rt.ui.click_box.call_args_list,
                         [call(target, focus_generation=0) for target in targets])
        self.assertEqual([c.args[0] for c in rt.key.call_args_list], ["menu", "menu", "menu"])
        self.assertEqual(rt.key.call_args_list[-1], call("menu", 0.5))
        rt.ui.wait_page.assert_not_called()


if __name__ == "__main__":
    unittest.main()
