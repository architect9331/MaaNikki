"""Offline farming regressions. Run with python -B scripts/test_jusen_dock_farm.py."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock, patch, call
import sys
import tempfile
import math
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from daily import dragon_animation as anim
from daily import dragonbone as db
from daily import jusen_dock_farm as farm
from daily import modal_handlers
from game_keys import parse_key
from navigation.models import NavigationError


class DragonAnimationTests(unittest.TestCase):
    def setUp(self):
        self.rt = Mock(stopped=False, _focus_generation=1)
        account = SimpleNamespace(region="CN", uid="123")
        self.enterContext(patch.object(anim.AccountState, "for_runtime", return_value=account))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(anim, "config_dir", return_value=Path(folder)))
        self.setting = anim.DragonAnimation(self.rt, Mock(), 2)
        self.setting._open = Mock()
        self.setting._save = Mock()

    def test_dragon_layout_switch_only_when_suit_missing(self):
        frame = np.zeros((720, 1280, 3), np.uint8)
        self.assertFalse(anim._layout_button(frame))
        for y in (89, 95, 101):
            frame[y:y+2, 1229:1241] = 255
        self.assertTrue(anim._layout_button(frame))
        self.setting._wait = Mock(return_value=(frame, None))
        self.setting._click = Mock()
        with patch.object(anim, "_visible", side_effect=[True, False, True, False, False]):
            self.setting._ensure_suit_layout()
            self.setting._ensure_suit_layout()
            self.setting._click.assert_not_called()
            self.setting._ensure_suit_layout()
        self.setting._click.assert_called_once_with([1232, 95])
        self.setting._wait.assert_called_with(anim.SUIT, guard=anim.FLOAT)

    def test_bow_list_scrolls_until_first_title_returns(self):
        frames = [np.full((720, 1280, 3), i, np.uint8) for i in range(3)]
        self.setting._wait = Mock(side_effect=[(frame, None) for frame in frames])
        self.rt.ui.scroll_unchanged.return_value = False
        with patch.object(anim, "_visible", side_effect=[False, False, True]):
            self.setting._bow_list_top()
        self.assertEqual(self.rt.ui.scroll.call_args_list, [call(anim.BOW_LIST, 1800)] * 2)
        self.assertEqual(self.setting._wait.call_args_list, [call(anim.BATTLE)] * 3)
        self.rt.ui.click_box.assert_not_called()

    def test_bow_list_at_top_skips_scroll(self):
        self.setting._wait = Mock(return_value=(object(), None))
        with patch.object(anim, "_visible", return_value=True):
            self.setting._bow_list_top()
        self.rt.ui.scroll.assert_not_called()

    def test_bow_list_scroll_is_bounded_and_never_picks_first_row_blindly(self):
        self.setting._wait = Mock(return_value=(np.zeros((720, 1280, 3), np.uint8), None))
        self.rt.ui.scroll_unchanged.return_value = False
        with patch.object(anim, "_visible", return_value=False):
            self.setting._bow_list_top()
        self.assertEqual(self.rt.ui.scroll.call_count, 4)
        self.rt.ui.click_box.assert_not_called()

    def test_only_lower_switch_is_read(self):
        frame = np.zeros((720, 1280, 3), np.uint8)
        frame[248:270, 817:838] = 245
        self.assertIsNone(anim.animation_state(frame))
        frame[315:324, 796:805] = 245
        self.assertIs(anim.animation_state(frame), False)
        frame[315:324, 796:805] = (119, 181, 223)
        frame[315:324, 827:836] = 245
        self.assertIs(anim.animation_state(frame), True)

    def test_disabled_stays_disabled(self):
        self.setting._read = Mock(return_value=False)
        self.setting.prepare()
        self.setting.restore()
        self.setting._save.assert_called_once()
        self.rt.ui.click_box.assert_not_called()
        self.assertFalse(self.setting.marker.exists())

    def test_enabled_is_disabled_then_restored_once(self):
        self.setting._read = Mock(side_effect=[True, False, False, True])
        self.setting.prepare()
        self.assertTrue(self.setting.marker.exists())
        self.setting.restore()
        self.setting.restore()
        self.assertFalse(self.setting.marker.exists())
        self.assertEqual(self.setting._save.call_count, 2)
        self.assertEqual(self.rt.ui.click_box.call_args_list,
                         [call([815, 319], focus_generation=None)] * 2)

    def test_interruption_before_acknowledgement_never_toggles_an_enabled_switch(self):
        self.setting._read = Mock(side_effect=[True, NavigationError("中断"), True])
        with self.assertRaises(NavigationError):
            self.setting.prepare()
        self.assertTrue(self.setting.marker.exists())
        self.setting.restore()
        self.assertFalse(self.setting.marker.exists())
        self.assertEqual(self.rt.ui.click_box.call_count, 1)

    def test_stop_and_failed_save_leave_durable_recovery_for_same_account(self):
        self.setting._read = Mock(side_effect=[True, False, False, True])
        self.setting.prepare()
        self.rt.stopped = True
        self.setting.restore()
        self.assertTrue(self.setting.marker.exists())
        self.rt.stopped = False
        self.setting._save.side_effect = NavigationError("无法保存")
        with self.assertRaises(NavigationError):
            self.setting.restore()
        self.assertTrue(self.setting.marker.exists())
        retry = anim.DragonAnimation(self.rt, Mock(), 1)
        retry._open, retry._save = Mock(), Mock()
        retry._read = Mock(side_effect=[False, True, False])
        retry.prepare()
        self.assertEqual(retry._open.call_args_list, [call(2), call(1)])
        self.assertFalse(retry.marker.exists())

    def test_unreadable_switch_never_clicks(self):
        self.setting._wait = Mock(return_value=(None, None))
        with self.assertRaises(NavigationError):
            self.setting.prepare()
        self.rt.ui.click_box.assert_not_called()
        self.assertFalse(self.setting.marker.exists())


class FarmingTests(unittest.TestCase):
    def setUp(self):
        context = Mock()
        context.tasker.stopping = False
        self.rt = rt = farm.JusenDockFarmRun(context)
        for name in ("ui", "log", "pause", "main", "game_keys", "_sync_bling_balance",
                     "_flush_adventure_report", "_wait_and_poll_toasts", "_sample_dragon_burst", "_run_batch_reset",
                     "_run_approach_route", "_execute_combat_burst", "_hold_binding",
                     "_enter_jihua_realm", "_exit_jihua_to_camp", "_recover_camp_position"):
            setattr(rt, name, Mock())
        rt.background_mode = lambda: False
        rt.recognize = Mock(return_value=SimpleNamespace(hit=True))
        # The default farm fixture already has the staff and cannot also show 铳.
        rt.recognize.side_effect = lambda node, fields=None, image=None: (
            SimpleNamespace(hit=False) if (fields or {}).get("expected") == "^铳$" else DEFAULT)
        rt._inspect_drops_and_caps = Mock()
        self.pose = SimpleNamespace(x=3768.12, y=9573.38, heading=359, heading_confidence=0.9)
        rt._locate_camp = Mock(return_value=self.pose)
        rt.capture = Mock(return_value=np.zeros((720, 1280, 3), dtype=np.uint8))
        self.animation = self.enterContext(patch.object(farm, "DragonAnimation")).return_value
        self.ready = self.enterContext(patch.object(farm, "burst_ready", return_value=True))
        rt.ui.network_notice_box.return_value = None
        rt.game_keys.get.side_effect = lambda name: parse_key("Q") if name == "falling" else None
        self.enterContext(patch.object(farm, "landed", return_value=True))
        self.enterContext(patch.object(farm, "MAC_CAMERA_BEHAVIOR", False))
        rt.hit = Mock(return_value=True)
        self.enterContext(patch.object(farm, "reference_frame", side_effect=lambda frame: frame))
        locator = Mock()
        rt._miraland_locator = Mock(return_value=locator)
        locator.camera_heading.side_effect = lambda *args: (self.pose.heading, self.pose.heading_confidence)
        for name in ("ForegroundInput", "focus_game", "inputs_allowed", "logs_dir", "write_json"):
            self.enterContext(patch.object(farm, name))

    def test_dragon_restores_heading_and_skips_goddess_actions(self):
        def refresh(rt, **kwargs):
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

    def test_one_initial_scan_finds_both_caps_before_changing_suit(self):
        rows = [SimpleNamespace(text=text, box=box) for text, box in [
            ("今日噗灵获取已达上限", [790, 80, 220, 25]),
            ("今日丝线获取已达上限", [810, 126, 203, 25])]]
        self.rt.recognize.return_value = SimpleNamespace(hit=True, filtered_results=rows)
        self.assertTrue(self.rt.run({"suit": "shadow", "stop_mode": "both_cap"}))
        self.rt.recognize.assert_called_once()
        self.assertEqual(self.rt.recognize.call_args.args[1]["roi"], [0, 0, 1280, 720])
        self.rt._run_approach_route.assert_not_called()
        self.rt._sync_bling_balance.assert_not_called()
        self.rt._enter_jihua_realm.assert_not_called()

    def test_initial_scan_ignores_generic_caps_and_respects_rounds_only(self):
        rows = [SimpleNamespace(text=text, box=[420, 80, 125, 25]) for text in
                ["今日经验已达上限", "噗灵×500", "今日心得已达上限噗灵×500", "今日丝线获取已达上限"]]
        self.rt.recognize.return_value = SimpleNamespace(hit=True, filtered_results=rows)
        stats = dict(bling_capped=False, thread_capped=False, generic_capped=False)
        self.assertFalse(self.rt._initial_caps("both_cap", stats))
        self.assertEqual(stats, dict(bling_capped=False, thread_capped=True, generic_capped=False))
        self.assertFalse(self.rt._initial_caps("rounds_only", stats))
        self.rt.recognize.assert_called_once()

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
        events = []

        def route(name, *, setup, flying):
            self.assertTrue(flying)
            self.assertEqual(name, "jusen_dock_dragonbone")
            events.append("teleport")
            nav = farm._ApproachRoute(self.rt.context, setup)
            nav.prepare_route({}, None, None)
            events.append("walk")
            return True

        self.rt._run_approach_route.side_effect = route
        self.rt._sync_bling_balance.side_effect = lambda stats, stage: events.append(stage)
        self.animation.prepare.side_effect = lambda: events.append("plan+animation")
        self.rt._hold_binding.side_effect = lambda _, key, seconds: events.append(key.code)
        self.enterContext(patch.object(farm, "floating_icon", side_effect=lambda _: events.append("float") or True))
        self.rt._opening_burst_ready = Mock(return_value=False)
        with patch.object(farm, "refresh_monsters", side_effect=lambda rt, **kw: events.append("contest")):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 1}))
        self.assertEqual(events, ["teleport", "初始", "plan+animation", "contest", 82, "float",
                                  "walk", 17, 82, "contest", 17, 82, "结束"])
        self.rt._opening_burst_ready.assert_not_called()
        farm.ForegroundInput.return_value.wait.assert_any_call(1.0, restore=False)
        self.assertEqual(events.count("初始"), 1)
        self.animation.prepare.assert_called_once()
        self.assertEqual(self.rt._hold_binding.call_count, 5)

    def test_dragon_reteleport_restarts_flight_without_reapplying_plan(self):
        self.rt._locate_camp.side_effect = [None] + [self.pose] * 16

        def route(name, *, setup, flying):
            nav = farm._ApproachRoute(self.rt.context, setup, flying=flying)
            nav.prepare_route({}, None, None)
            nav.after_route_reteleport()
            return True

        self.rt._run_approach_route.side_effect = route
        with patch.object(self.rt, "_start_dragon_flight") as flight, patch.object(farm, "refresh_monsters"):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 1}))
        self.assertEqual(flight.call_count, 2)
        self.animation.prepare.assert_called_once()
        setup = Mock()
        farm._ApproachRoute(self.rt.context, setup).after_route_reteleport()
        setup.assert_not_called()

    def test_dragon_setup_failure_aborts_walk_and_restores(self):
        self.rt._locate_camp.return_value = None
        walk = Mock()

        def route(name, *, setup, flying):
            self.assertTrue(flying)
            setup()
            walk()

        self.rt._run_approach_route.side_effect = route
        self.animation.prepare.side_effect = farm.NavigationError("未确认开关")
        self.assertFalse(self.rt.run({"suit": "dragonbone", "rounds": 1}))
        walk.assert_not_called()
        self.animation.restore.assert_called_once()
        self.rt._hold_binding.assert_not_called()

    def test_dragon_flight_missed_icon_never_repeats_toggle_or_walks(self):
        inputs = Mock()
        with patch.object(farm, "refresh_monsters"), patch.object(farm, "floating_icon", return_value=False):
            with self.assertRaisesRegex(NavigationError, "浮空图标"):
                self.rt._start_dragon_flight(inputs, parse_key("T"))
        self.rt._hold_binding.assert_called_once_with(inputs, parse_key("T"), 0.12)

    def test_dragon_flight_routes_disable_jumps_only_on_runtime_copy(self):
        from daily.route_test import test_document
        for spot in farm.DRAGON_SPOTS.values():
            settings = {"route": spot.route, "mode": "full"}
            original, spec = test_document(farm.RESOURCE, settings)
            nav = farm._ApproachRoute(self.rt.context, None, flying=True)
            with patch.object(farm.RouteTest, "run_single") as run:
                nav.run_single(settings, prepared=(original, spec))
            flight, _ = run.call_args.kwargs["prepared"]
            self.assertEqual([(p.x, p.y, p.radius) for p in original.points],
                             [(p.x, p.y, p.radius) for p in flight.points])
            self.assertFalse(any(p.jump for p in flight.points))
            self.assertFalse(any(p["jump"] for p in flight.document["points"]))
            self.assertFalse(flight.allow_recovery_jump)
            self.assertTrue(original.allow_recovery_jump)
            self.assertTrue(any(p.jump for p in original.points))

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

        def refresh(rt, **kwargs):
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
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 2, "navigate": False}))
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
        with patch.object(farm, "refresh_monsters", lambda rt, **kw: setattr(self.pose, "heading", 90)), \
             patch.object(farm, "relative_camera", return_value=False):
            self.assertFalse(self.rt.run({"suit": "dragonbone", "rounds": 1}))
        self.assertEqual([c.args[1].code for c in self.rt._hold_binding.call_args_list], [17, 82])

    def test_cap_before_r_does_not_require_banner(self):
        def cap(inputs, stats, last_poll, burst_at):
            stats["bling_capped"] = True
            return True

        self.rt._sample_dragon_burst.side_effect = cap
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
            if self.rt._inspect_drops_and_caps.call_count == 3:
                stats["thread_capped"] = True

        self.rt._inspect_drops_and_caps.side_effect = inspect
        with patch.object(farm, "refresh_monsters") as refresh, patch.object(farm, "time") as clock, \
             patch.object(self.rt, "_wait_dragon_return"), patch.object(farm, "spirit_visible", return_value=False):
            clock.monotonic.side_effect = range(100)
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 3, "stop_mode": "both_cap"}))
        self.assertEqual(self.rt._inspect_drops_and_caps.call_count, 3)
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

    def test_shadow_checks_element_after_teleport_before_route(self):
        rt = self.rt
        events = []
        camp = SimpleNamespace(x=farm.CAMP_FIGHT_X, y=farm.CAMP_FIGHT_Y)
        def locate(**kwargs):
            events.append("locate")
            return camp if "route" in events else None

        rt._locate_camp.side_effect = locate
        def route(name, *, setup):
            events.append("teleport")
            setup()
            events.append("route")
            return True

        rt._run_approach_route.side_effect = route
        rt._enter_jihua_realm.side_effect = lambda: events.append("realm") or "entered"
        rt._execute_shadow_charge = Mock(side_effect=lambda *args, **kw: events.append("charge"))
        with patch.object(rt, "_apply_plan", side_effect=lambda *args, **kw: events.append("plan")), patch.object(
            farm.shadow_staff, "ensure_element", side_effect=lambda *args: events.append("element")
        ):
            self.assertTrue(rt.run({"suit": "shadow", "rounds": 1}))
        self.assertEqual(events, ["locate", "teleport", "plan", "element", "route", "locate", "charge"])
        rt._exit_jihua_to_camp.assert_not_called()
        self.assertFalse(rt._execute_shadow_charge.call_args.kwargs["open_calendar"])
        rt._inspect_drops_and_caps.assert_called_once()
        self.assertEqual(farm.write_json.call_args.args[1]["completed_rounds"], 1)

    def test_goddess_approach_clears_first_then_refreshes_once_per_remaining_round(self):
        rt = self.rt
        events = []
        camp = SimpleNamespace(x=farm.CAMP_FIGHT_X, y=farm.CAMP_FIGHT_Y)
        rt._locate_camp.side_effect = [None, camp]
        rt._run_approach_route.side_effect = lambda name, *, setup: setup() or True
        rt._enter_jihua_realm.side_effect = lambda: events.append("enter") or "entered"
        rt._exit_jihua_to_camp.side_effect = lambda *_: events.append("exit") or True
        rt._execute_combat_burst.side_effect = lambda *a, **kw: events.append("attack")
        self.assertTrue(rt.run({"rounds": 3, "batch_size": 2}))
        self.assertEqual(events, ["attack", "enter", "exit", "attack", "enter", "exit", "attack"])
        self.assertEqual(farm.write_json.call_args.args[1]["completed_rounds"], 3)
        rt._run_batch_reset.assert_called_once()

    def test_first_clear_cap_stops_without_realm_or_extra_round(self):
        rt = self.rt
        rt._locate_camp.side_effect = [None, SimpleNamespace(x=farm.CAMP_FIGHT_X, y=farm.CAMP_FIGHT_Y)]
        rt._run_approach_route.side_effect = lambda name, *, setup: setup() or True
        rt._execute_combat_burst.side_effect = lambda *a, stats, **kw: stats.update(bling_capped=True)
        self.assertTrue(rt.run({"rounds": 3, "stop_mode": "bling_cap"}))
        rt._enter_jihua_realm.assert_not_called()
        rt._execute_combat_burst.assert_called_once()
        result = farm.write_json.call_args.args[1]
        self.assertEqual((result["completed_rounds"], result["stop_reason"]), (1, "daily_cap_reached"))

    def test_manual_goddess_start_at_camp_still_refreshes_first(self):
        rt = self.rt
        rt._locate_camp.return_value = SimpleNamespace(x=farm.CAMP_FIGHT_X, y=farm.CAMP_FIGHT_Y)
        events = []
        rt._enter_jihua_realm.side_effect = lambda: events.append("enter") or "entered"
        rt._exit_jihua_to_camp.side_effect = lambda *_: events.append("exit") or True
        rt._execute_combat_burst.side_effect = lambda *a, **kw: events.append("attack")
        self.assertTrue(rt.run({"navigate": False, "rounds": 1}))
        rt._run_approach_route.assert_not_called()
        self.assertEqual(events, ["enter", "exit", "attack"])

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

    def test_shadow_staff_without_list_icon_never_clicks_blindly(self):
        rt = self.rt
        rt.recognize.side_effect = lambda node, fields, image: SimpleNamespace(
            hit=fields["expected"] in ("^漂浮$", "^法杖$", "^世界$"))
        frame = np.full((720, 1280, 3), 100, np.uint8)
        rt.capture.return_value = frame
        farm.shadow_staff.select_staff(rt)
        self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list], [[152, 304]])

    def test_shadow_staff_clicks_visible_choice_even_when_left_slot_matches(self):
        rt = self.rt
        staff = farm.shadow_staff
        rt.recognize.side_effect = lambda node, fields, image: SimpleNamespace(
            hit=fields["expected"] in ("^漂浮$", "^世界$"))
        icon = np.clip(120 + staff._staff_templates()[0], 0, 255).astype(np.uint8)
        left = np.full((720, 1280, 3), 120, np.uint8)
        left[277:331, 125:179] = icon[:, :, None]
        both = left.copy()
        both[128:182, 1077:1131] = icon[:, :, None]
        rt.ui.wait_page.side_effect = lambda check: check()
        for delay in (0, 2):
            with self.subTest(delay=delay):
                rt.capture.side_effect = [left] + [left] * delay + [both, left]
                rt.ui.click_box.reset_mock()
                rt.ui.wait_page.reset_mock()
                staff.select_staff(rt)
                self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list],
                                 [[152, 304], [1104, 155]])
                rt.ui.wait_page.assert_called_once()

    def test_shadow_gun_remaining_after_staff_click_prevents_save(self):
        rt = self.rt
        staff = farm.shadow_staff
        icon = np.clip(120 + staff._staff_templates()[0], 0, 255).astype(np.uint8)
        frame = np.full((720, 1280, 3), 120, np.uint8)
        frame[128:182, 1077:1131] = icon[:, :, None]
        rt.capture.return_value = frame
        # Even a spurious left-slot match must not override an explicit 铳 label.
        rt.recognize.side_effect = lambda node, fields, image: SimpleNamespace(
            hit=fields["expected"] in ("^漂浮$", "^法杖$")
            or (fields["expected"] == "^铳$" and fields["only_rec"]))
        rt.ui.wait_page.side_effect = lambda check: check()
        with patch.object(rt, "_open_farm_plan"), self.assertRaisesRegex(NavigationError, "取消保存"):
            rt._apply_plan(Mock(), 0, shadow=True)
        self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list],
                         [[152, 304], [1104, 155]])
        rt.ui.asset.assert_not_called()
        rt.ui.click_asset.assert_not_called()

    def test_shadow_gun_reopens_attack_list_then_confirms_staff_before_save(self):
        rt = self.rt
        staff = farm.shadow_staff
        gun = np.full((720, 1280, 3), 120, np.uint8)
        listing = gun.copy()
        listing[128:182, 1077:1131] = np.clip(
            120 + staff._staff_templates()[0], 0, 255).astype(np.uint8)[:, :, None]
        equipped = gun.copy()
        rt.capture.side_effect = [gun] * 5 + [listing, equipped, equipped, equipped]
        rt.recognize.side_effect = lambda node, fields, image: SimpleNamespace(
            hit=fields["expected"] in ("^漂浮$", "^法杖$")
            or (fields["expected"] == "^全部$" and image is gun)
            or (fields["expected"] == "^铳$" and image is not equipped))
        rt.ui.wait_page.side_effect = lambda check: check()
        rt.ui.asset.return_value = [150, 660]
        with patch.object(rt, "_open_farm_plan"):
            rt._apply_plan(Mock(), 0, shadow=True)
        self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list],
                         [[152, 304], [152, 304], [1104, 155], [150, 660]])

    def test_shadow_shields_before_each_turn_and_checks_element_once(self):
        self.rt._nudge_to_point = Mock()
        self.rt._face_monsters = Mock(return_value=True)
        self.rt._enter_jihua_realm.return_value = "entered"
        self.rt.game_keys.get.return_value = parse_key("Q")
        actions = Mock()
        inputs = farm.ForegroundInput.return_value
        attack = inputs.bindings.get.return_value
        actions.attach_mock(inputs._down, "down")
        actions.attach_mock(inputs._up, "up")
        actions.attach_mock(self.rt._face_monsters, "turn")
        with patch.object(farm.shadow_staff, "select_staff") as select, \
             patch.object(farm.shadow_staff, "element_score", return_value=.92) as score:
            self.assertTrue(self.rt.run({"suit": "shadow", "rounds": 2, "batch_size": 1}))
        select.assert_called_once_with(self.rt)
        self.rt.ui.asset.assert_called_once_with("ButtonAbilitySave", image=self.rt.capture.return_value)
        self.rt.ui.click_box.assert_called_once_with(self.rt.ui.asset.return_value,
                                                     focus_generation=self.rt._focus_generation)
        self.assertEqual(score.call_count, 2)
        self.assertEqual(self.rt._exit_jihua_to_camp.call_count, 2)
        self.assertEqual(actions.mock_calls, [
            call.down(parse_key("Q"), restore=False),
            call.turn(farm.ForegroundInput.return_value),
            call.down(attack, restore=False),
            call.up(parse_key("Q")),
            call.up(attack),
        ] * 2)
        self.rt._execute_combat_burst.assert_not_called()
        self.rt._run_batch_reset.assert_called_once()

    def test_shadow_delayed_cap_releases_attack_without_counting_extra_round(self):
        rt = self.rt
        rt._nudge_to_point = Mock()
        rt._face_monsters = Mock(return_value=True)
        inputs = farm.ForegroundInput.return_value
        events = []
        rt._enter_jihua_realm.side_effect = lambda: events.append("enter") or "entered"
        rt._exit_jihua_to_camp.side_effect = lambda *_: events.append("exit") or True
        inputs.release.side_effect = lambda: events.append("release")
        inputs._down.side_effect = lambda *a, **kw: events.append("down")
        inputs._up.side_effect = lambda *a: events.append("up")
        rt.key = Mock(side_effect=lambda *a: events.append("calendar") or True)
        rt.ui.wait_page.return_value = True

        def delayed_cap(frame, stats, **kwargs):
            events.append(("check", stats["completed_rounds"]))
            stats["bling_capped"] = True

        rt._inspect_drops_and_caps.side_effect = delayed_cap
        with patch.object(farm.shadow_staff, "select_staff"), patch.object(
                farm.shadow_staff, "element_score", return_value=.92):
            self.assertTrue(rt.run({"suit": "shadow", "rounds": 3, "stop_mode": "bling_cap"}))
        self.assertEqual(events, ["enter", "exit", "down", "down", "up", "up", "calendar",
                                  "enter", "exit", "down", "down", ("check", 1), "release", "release"])
        rt._recover_camp_position.assert_called_once()
        result = farm.write_json.call_args.args[1]
        self.assertEqual((result["completed_rounds"], result["stop_reason"]), (1, "daily_cap_reached"))

    def test_shadow_ocr_counts_towards_hold_and_fast_calendar(self):
        rt, inputs, now = self.rt, Mock(generation=0), [100.0]
        rt._face_monsters = Mock(return_value=True)
        events = []

        def advance(seconds, **kwargs):
            now[0] += seconds

        def inspect(*args, **kwargs):
            events.append(("check", now[0]))
            advance(0.3)

        inputs.wait.side_effect = advance
        rt._face_monsters.side_effect = lambda _: advance(.25) or True
        inputs.bindings.get.return_value = parse_key("F")
        inputs._down.side_effect = lambda key, **k: events.append(("down", key.code, now[0]))
        inputs._up.side_effect = lambda key: events.append(("up", key.code, now[0]))
        rt._inspect_drops_and_caps.side_effect = inspect
        rt.key = Mock(side_effect=lambda key, delay: events.append((key, now[0])) or True)
        rt.ui.wait_page.return_value = True
        with patch.object(farm, "time") as clock:
            clock.monotonic.side_effect = lambda: now[0]
            self.assertTrue(rt._execute_shadow_charge(
                inputs, parse_key("Q"), 2500, {"completed_rounds": 1, "stop_mode": "rounds_only"},
                previous_drops=True, open_calendar=True))
        self.assertEqual(events, [("down", 81, 100.0), ("down", 70, 100.25), ("check", 100.25),
                                  ("up", 81, 101.0), ("up", 70, 102.75), ("calendar", 103.15)])

    def test_shadow_short_charge_releases_attack_before_shield(self):
        rt, inputs, now = self.rt, Mock(generation=0), [0.0]
        rt._face_monsters = Mock(return_value=True)
        inputs.bindings.get.return_value = parse_key("F")
        inputs.wait.side_effect = lambda seconds, **kwargs: now.__setitem__(0, now[0] + seconds)
        releases = []
        inputs._up.side_effect = lambda key: releases.append((key.code, now[0]))
        with patch.object(farm, "time") as clock:
            clock.monotonic.side_effect = lambda: now[0]
            rt._execute_shadow_charge(inputs, parse_key("Q"), 250, {})
        self.assertEqual(releases, [(70, .25), (81, 1.0)])

    def test_shadow_ocr_failure_releases_attack(self):
        rt, inputs = self.rt, Mock(generation=0)
        rt._face_monsters = Mock(return_value=True)
        rt._inspect_drops_and_caps.side_effect = NavigationError("ocr failed")
        with self.assertRaisesRegex(NavigationError, "ocr failed"):
            rt._execute_shadow_charge(inputs, parse_key("Q"), 2500, {"completed_rounds": 1}, previous_drops=True)
        inputs.release.assert_called_once()

    def test_shadow_final_attack_checks_once_without_extra_realm(self):
        rt = self.rt
        rt._nudge_to_point = Mock()
        rt._face_monsters = Mock(return_value=True)
        rt._enter_jihua_realm.return_value = "entered"
        with patch.object(farm.shadow_staff, "select_staff"), patch.object(
                farm.shadow_staff, "element_score", return_value=.92):
            self.assertTrue(rt.run({"suit": "shadow", "rounds": 1}))
        rt._enter_jihua_realm.assert_called_once()
        rt._wait_and_poll_toasts.assert_not_called()
        rt._inspect_drops_and_caps.assert_called_once()
        farm.ForegroundInput.return_value.wait.assert_called_with(0.5, restore=False)

    def test_shadow_drop_rows_accept_framework_rect(self):
        from maa.define import Rect

        row = SimpleNamespace(box=Rect(50, 370, 90, 20), text="噗灵", score=.98)
        result = SimpleNamespace(hit=True, filtered_results=[row])
        self.assertEqual(farm._extract_ocr_rows(result), [("噗灵", [50, 370, 90, 20])])

    def test_shadow_custom_charge_and_plan(self):
        self.rt._nudge_to_point = Mock()
        self.rt._face_monsters = Mock(return_value=True)
        self.rt._enter_jihua_realm.return_value = "entered"
        with patch.object(farm, "Ability") as helper, patch.object(farm.shadow_staff, "select_staff"), \
             patch.object(farm.shadow_staff, "element_score", side_effect=[.2, .2, .9, .9, .9, .9]):
            self.assertTrue(self.rt.run({"suit": "shadow", "ability_plan": 4, "charge_ms": 2851, "q_key": "F", "rounds": 1}))
        helper.return_value.change_plan.assert_called_once_with(4)
        inputs = farm.ForegroundInput.return_value
        self.rt._hold_binding.assert_called_once_with(inputs, parse_key("E"), .1)
        inputs._down.assert_any_call(parse_key("F"), restore=False)
        inputs._up.assert_any_call(parse_key("F"))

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

    def test_shadow_staff_clicks_icon_in_both_layouts(self):
        staff = farm.shadow_staff
        icon = np.clip(120 + staff._staff_templates()[0], 0, 255).astype(np.uint8)
        rt = self.rt
        rt.recognize.side_effect = lambda node, fields, image: SimpleNamespace(hit=fields["expected"] == "^漂浮$")
        rt.ui.wait_page.side_effect = lambda check: check()
        for x, y in ((1025, 310), (1103, 155)):
            frame = np.full((720, 1280, 3), 120, np.uint8)
            frame[y-27:y+27, x-27:x+27] = icon[:, :, None]
            selected = frame.copy()
            selected[277:331, 125:179] = icon[:, :, None]
            rt.capture.side_effect = [frame, frame, selected]
            rt.ui.click_box.reset_mock()
            staff.select_staff(rt)
            self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list], [[152, 304], [x, y]])

    def test_shadow_staff_no_blind_click_when_icon_missing(self):
        rt = self.rt
        rt.capture.return_value = np.zeros((720, 1280, 3), np.uint8)
        rt.recognize.side_effect = lambda node, fields, image: SimpleNamespace(hit=fields["expected"] == "^漂浮$")
        with self.assertRaisesRegex(NavigationError, "未找到法杖图标"):
            farm.shadow_staff.select_staff(rt)
        self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list], [[152, 304]])

    def test_shadow_missing_world_never_presses_e(self):
        self.rt.hit.return_value = False
        with self.assertRaises(NavigationError):
            farm.shadow_staff.ensure_element(self.rt, Mock(), parse_key("E"))
        self.rt._hold_binding.assert_not_called()

    def test_shadow_wrong_heading_prevents_charge(self):
        self.rt._face_monsters = Mock(return_value=False)
        inputs = Mock()
        with self.assertRaises(NavigationError):
            self.rt._execute_shadow_charge(inputs, parse_key("Q"), 2500, {"completed_rounds": 0})
        inputs._down.assert_called_once_with(parse_key("Q"), restore=False)
        inputs.release.assert_called_once()
        inputs.hold.assert_not_called()

    def test_shadow_interrupted_q_prevents_turn_and_charge(self):
        self.rt._face_monsters = Mock(return_value=True)
        inputs = Mock(generation=0)
        inputs._down.side_effect = lambda *a, **kw: setattr(inputs, "generation", 1)
        with self.assertRaises(NavigationError):
            self.rt._execute_shadow_charge(inputs, parse_key("Q"), 2500, {"completed_rounds": 0})
        inputs._down.assert_called_once_with(parse_key("Q"), restore=False)
        inputs.release.assert_called_once()
        self.rt._face_monsters.assert_not_called()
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

    def test_goddess_wakes_camera_only_on_mac(self):
        for mac in (True, False):
            with self.subTest(mac=mac), patch.object(farm, "MAC_CAMERA_BEHAVIOR", mac), \
                 patch.object(farm, "relative_camera") as camera:
                self.rt._face_monsters = Mock()
                inputs = Mock()
                farm.JusenDockFarmRun._execute_combat_burst(
                    self.rt, inputs, skill_binding=parse_key("E"), with_batch_tail=False,
                    stats={"bling_capped": True, "generic_capped": False})
                self.assertEqual(camera.call_args_list, [call(inputs.controller, 1, 0)] if mac else [])

    def test_dragon_animation_once_per_task(self):
        with patch.object(farm, "refresh_monsters"):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "ability_plan": 2, "rounds": 2}))
        farm.DragonAnimation.assert_called_once_with(self.rt, farm.ForegroundInput.return_value, 2)
        self.assertEqual(self.animation.method_calls, [call.prepare(), call.restore()])

    def test_dragon_animation_cleanup_on_failure(self):
        with patch.object(farm, "refresh_monsters", side_effect=NavigationError("加载失败")):
            self.assertFalse(self.rt.run({"suit": "dragonbone", "rounds": 2}))
        self.assertEqual(self.animation.method_calls, [call.prepare(), call.restore()])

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
        self.rt.game_keys.get.side_effect = lambda name: self.assertNotEqual(name, "falling")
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
        def refresh(rt, **kwargs):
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
        with patch.object(self.animation, "prepare", lambda: events.append(("plan", farm.DragonAnimation.call_args.args[2]))), \
             patch.object(farm, "refresh_monsters", lambda rt, **kw: events.append("calendar")):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "ability_plan": 2, "rounds": 1}))
        attack = [("down", 0), 0.2, ("up", 0), 17, 82, 0.5]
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
        with patch.object(farm, "refresh_monsters", lambda rt, **kw: events.append("calendar")), \
             patch.object(farm, "spirit_visible", banner):
            self.assertTrue(self.rt.run({"suit": "dragonbone", "rounds": 2}))
        self.assertEqual(events, [17, 82, "scan", "scan", "calendar", 17, 82, "scan",
                                  "calendar", 17, 82, "scan"])

    def test_missing_banner_retries_custom_key_without_reopening_calendar(self):
        self.ready.side_effect = [False] * 4
        rt = self.rt
        with patch.object(farm, "refresh_monsters") as refresh, patch.object(farm, "time") as clock, \
             patch.object(rt, "_wait_dragon_return"), patch.object(farm, "spirit_visible", return_value=False):
            clock.monotonic.side_effect = range(0, 500, 1)
            self.assertFalse(rt.run({"suit": "dragonbone", "rounds": 3, "dragon_r_key": "T"}))
        refresh.assert_called_once()
        keys = [c.args[1].code for c in rt._hold_binding.call_args_list]
        self.assertGreater(len(keys), 2)
        self.assertEqual(keys, [17] + [84] * (len(keys) - 1))
        self.assertIn("按 T 后", farm.write_json.call_args.args[1]["stop_reason"])

    def _screen_follow(self, *, hud=lambda now: True, banner=lambda now, presses: False,
                    inspect=None, stop_mode="bling_cap"):
        """Run the shared follow-up against a simulated clock; return press times."""
        rt, now, presses = self.rt, [100.0], []
        stats = {"stop_mode": stop_mode, "bling_capped": False, "thread_capped": False, "generic_capped": False}

        def advance(seconds, **kwargs):
            now[0] += seconds

        def sample(*args):
            advance(farm.DRAGON_FOLLOW_EARLIEST_SECONDS)
            return hud(now[0] - 100.0)

        rt._sample_dragon_burst.side_effect = sample
        def hold(inputs, key, seconds):
            presses.append(round(now[0] - 100.0, 2))
            now[0] += seconds

        rt._hold_binding.side_effect = hold
        rt.hit.side_effect = lambda *a, **k: hud(now[0] - 100.0)
        if inspect:
            rt._inspect_drops_and_caps.side_effect = lambda frame, stats, **k: inspect(stats, presses)
        inputs = Mock()
        inputs.wait.side_effect = advance
        with patch.object(farm, "time") as clock, \
             patch.object(farm, "spirit_visible", side_effect=lambda rt, frame: banner(now[0] - 100.0, presses)):
            clock.monotonic.side_effect = lambda: now[0]
            try:
                rt._follow_dragon_by_screen(inputs, stats, [0.0], parse_key("R"), "R")
            except NavigationError as error:
                return presses, str(error)
        return presses, None

    def test_dragon_rechecks_hud_after_quiet_window(self):
        rt, inputs, now = self.rt, Mock(), [102.1]
        inputs.wait.side_effect = lambda seconds, **kw: now.__setitem__(0, now[0] + seconds)
        rt.hit = Mock(return_value=False)
        with patch.object(farm, "time") as clock:
            clock.monotonic.side_effect = lambda: now[0]
            self.assertFalse(farm.JusenDockFarmRun._sample_dragon_burst(rt, inputs, {}, [0.0], 100.0))
        self.assertAlmostEqual(now[0], 102.4)
        rt.hit.assert_called_once_with("MaaNikki_MainDetected", image=rt.capture.return_value)

    def test_dragon_first_follow_includes_burst_key_hold(self):
        rt, inputs, now = self.rt, Mock(), [100.12]
        inputs.wait.side_effect = lambda seconds, **kw: now.__setitem__(0, now[0] + seconds)
        rt._sample_dragon_burst = farm.JusenDockFarmRun._sample_dragon_burst.__get__(rt)
        rt.hit = Mock(return_value=True)
        times = []
        rt._hold_binding.side_effect = lambda *args: times.append(now[0])
        with patch.object(farm, "time") as clock, patch.object(farm, "spirit_visible", return_value=True):
            clock.monotonic.side_effect = lambda: now[0]
            rt._follow_dragon_by_screen(inputs, {"stop_mode": "rounds_only"}, [0.0],
                                        parse_key("R"), "R", burst_at=100.0)
        self.assertEqual(times, [102.4])

    def test_dragon_no_second_press_during_banner_delay(self):
        for delay in (0.3, 0.5):
            with self.subTest(delay=delay):
                presses, error = self._screen_follow(
                    banner=lambda now, keys: now >= keys[0] + 0.12 + delay - 0.0001)
                self.assertIsNone(error)
                self.assertEqual(presses, [2.4])

    def test_dragon_defers_drop_and_hud_checks_until_banner(self):
        events = []

        def banner(now, keys):
            events.append("scan")
            return now >= keys[0] + 0.4

        presses, error = self._screen_follow(
            banner=banner, inspect=lambda *_: events.append("drops"))
        self.assertIsNone(error)
        self.assertEqual(presses, [2.4])
        self.assertGreater(events.count("scan"), 1)
        self.assertEqual(events, ["scan"] * events.count("scan") + ["drops"])
        self.rt.hit.assert_not_called()

    def test_dragon_retries_after_observation_window(self):
        presses, error = self._screen_follow(banner=lambda now, keys: len(keys) == 3)
        self.assertIsNone(error)
        self.assertEqual(presses, [2.4, 3.02, 3.64])

    def test_dragon_waits_for_cutscene_then_repeats_ignored_follow_key(self):
        # HUD returns after 7 s and the burst swallows the key for another 2.5 s.
        presses, error = self._screen_follow(
            hud=lambda now: now >= 7,
            banner=lambda now, presses: any(9.5 <= at <= now - 0.5 for at in presses))
        self.assertIsNone(error)
        self.assertGreaterEqual(presses[0], 7)
        self.assertGreaterEqual(presses[-1], 9.5)
        self.assertLess(presses[-1], 11)
        self.assertTrue(all(b - a >= farm.DRAGON_FOLLOW_OBSERVE_SECONDS - 0.01 for a, b in zip(presses, presses[1:])))

    def test_dragon_never_presses_again_while_hud_is_hidden(self):
        presses, error = self._screen_follow(hud=lambda now: now < 2.5)
        self.assertEqual(len(presses), 1)
        self.assertIn("按 R 后", error)

    def test_dragon_ignores_banner_before_first_press(self):
        presses, error = self._screen_follow(banner=lambda now, presses: True)
        self.assertIsNone(error)
        self.assertEqual(len(presses), 1)

    def test_dragon_missing_banner_stops_after_timeout(self):
        presses, error = self._screen_follow()
        self.assertIn("按 R 后", error)
        self.assertLessEqual(presses[-1] - presses[0], farm.DRAGON_SPIRIT_TIMEOUT_SECONDS)

    def test_dragon_missing_hud_still_presses_once_after_timeout(self):
        presses, error = self._screen_follow(hud=lambda now: False)
        self.assertEqual(len(presses), 1)
        self.assertGreaterEqual(presses[0], farm.DRAGON_BURST_HUD_TIMEOUT_SECONDS)
        self.assertIn("按 R 后", error)

    def test_dragon_cap_before_follow_key_presses_once_without_banner(self):
        presses, error = self._screen_follow(inspect=lambda stats, presses: stats.update(bling_capped=True))
        self.assertIsNone(error)
        self.assertEqual(len(presses), 1)

    def test_banner_waits_for_natural_landing_before_calendar(self):
        self.ready.return_value = False
        rt, events = self.rt, []
        rt._hold_binding.side_effect = lambda inputs, key, seconds: events.append(key.code)
        self.enterContext(patch.object(farm, "landed", side_effect=lambda frame: events.append("land") or True))
        with patch.object(rt, "_align_dragon", side_effect=lambda *a: events.append("aim")), \
             patch.object(farm, "refresh_monsters",
                          side_effect=lambda rt, just_landed=False: events.append(("calendar", just_landed))), \
             patch.object(rt, "_wait_dragon_return"), \
             patch.object(farm, "spirit_visible", side_effect=lambda *a: events.append("banner") or True):
            self.assertTrue(rt.run({"suit": "dragonbone", "rounds": 2}))
        self.assertEqual(events, ["aim", ("calendar", False), "aim", 17, 82, "banner", "land",
                                  ("calendar", True), "aim", 17, 82, "banner", "land"])

    def test_calendar_opens_at_once_after_landing_with_full_fallback(self):
        for confirmed, opened, full_checks in ((True, True, 0), (True, False, 1), (False, True, 1)):
            rt = Mock(stopped=False)
            rt.ui.wait_page.return_value = opened
            with self.subTest(confirmed=confirmed, opened=opened), patch.object(db, "_open_contest"), \
                 patch.object(db, "_click"), patch.object(db, "_wait"), patch.object(db, "_open_pause_menu"):
                db.refresh_monsters(rt, just_landed=confirmed)
            self.assertEqual(rt.ui.calendar.call_count, full_checks)
            self.assertEqual(call("calendar", 0) in rt.key.call_args_list, confirmed)

    def test_mac_aligns_only_after_the_contest(self):
        for mac, expected in ((True, ["calendar", "align"]), (False, ["align", "calendar", "align"])):
            events = []
            with self.subTest(mac=mac), patch.object(farm, "MAC_CAMERA_BEHAVIOR", mac), \
                 patch.object(farm, "refresh_monsters", side_effect=lambda rt, **kw: events.append("calendar")), \
                 patch.object(farm, "spirit_visible", return_value=True), \
                 patch.object(self.rt, "_wait_dragon_return"), \
                 patch.object(self.rt, "_align_dragon", side_effect=lambda *a: events.append("align")):
                self.rt._dragon_round(Mock(), {"initial_heading": 359, "stop_mode": "bling_cap", "bling_capped": False,
                                               "thread_capped": False, "generic_capped": False})
            self.assertEqual(events, expected)

    def _screen_landing(self, frames):
        """Return how long the landing wait took on a simulated clock."""
        rt, now = self.rt, [100.0]
        rt.capture = Mock(side_effect=lambda: frames(now[0] - 100.0))
        inputs = Mock()
        inputs.wait.side_effect = lambda seconds, **kwargs: now.__setitem__(0, now[0] + seconds)
        stats = {"stop_mode": "bling_cap", "bling_capped": False, "thread_capped": False, "generic_capped": False}
        with patch.object(farm, "time") as clock, patch.object(farm, "landed", side_effect=lambda frame: frame):
            clock.monotonic.side_effect = lambda: now[0]
            rt._wait_dragon_landing(inputs, stats, [0.0])
        return now[0] - 100.0

    def test_screen_landing_follows_the_jump_icon(self):
        for seconds, expected in ((0.1, 0.5), (0.5, 0.5), (2.7, 3.0), (5.0, 5.0)):
            with self.subTest(seconds=seconds):
                self.assertAlmostEqual(self._screen_landing(lambda now: now >= seconds), expected)

    def test_screen_landing_skips_missing_frames(self):
        frames = iter([None, None, False, True])
        self.assertAlmostEqual(self._screen_landing(lambda now: next(frames)), 2.0)

    def test_screen_landing_wait_is_bounded(self):
        with self.assertRaisesRegex(NavigationError, "未确认落地"):
            self._screen_landing(lambda now: False)
        self.assertEqual(self.rt.capture.call_count, 10)

    def test_screen_landing_stops_at_cap(self):
        self.rt._inspect_drops_and_caps.side_effect = lambda frame, stats, **k: stats.update(bling_capped=True)
        self.assertEqual(self._screen_landing(lambda now: False), 0.5)

    def test_dragon_float_and_landing_are_distinct(self):
        frame = np.zeros((720, 1280, 3), np.uint8)
        frame[630:684, 1190:1236] = db._FLOAT_MASK[:, :, None]
        self.assertTrue(db.floating_icon(frame))
        self.assertFalse(db.landed(frame))
        frame[:] = 255
        self.assertFalse(db.floating_icon(frame))

    def test_landed_needs_pink_hair_of_icon_size(self):
        frame = np.full((720, 1280, 3), (90, 130, 140), np.uint8)
        self.assertFalse(db.landed(frame))
        frame[630:640, 1192:1210] = (205, 200, 245)
        self.assertTrue(db.landed(frame))
        frame[:] = (205, 200, 245)
        self.assertFalse(db.landed(frame))
        frame[:] = (240, 245, 250)
        self.assertFalse(db.landed(frame))
        self.assertFalse(db.landed(frame[:80, :200]))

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
        self.rt._sample_dragon_burst = Mock(return_value=False)
        with patch.object(farm, "spirit_visible", return_value=True):
            self.rt._follow_dragon_by_screen(Mock(), {"stop_mode": "rounds_only"}, [0.0], parse_key("R"), "R")
        self.assertEqual(len(closed), 1)
        self.rt._hold_binding.assert_called_once()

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
