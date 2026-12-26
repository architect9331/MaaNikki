"""Offline gameplay regressions: python/python.exe -B scripts/test_gameplay.py."""
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "agent"))
from _test_env import configure_maafw_env, ensure_build_temp_dir
configure_maafw_env(ROOT)
from action.daily_tasks import DailyRun
from daily.starsea import Starsea, CRYSTAL_CENTERS, marker_location, select_crystal_route, crystal_pan
from daily.crown import Crown, parse_progress
from daily.runtime import Executors
from action.claim_daily_rewards import ClaimDailyRewardsAction
from daily.gameplay import Gameplay


class Clock:
    def __init__(self):
        self.now = 0.0

    def pause(self, seconds):
        self.now += seconds
        return True


class GameplayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=ensure_build_temp_dir(ROOT))
        self.addCleanup(directory.cleanup)
        root = patch("action.daily_tasks.ROOT", Path(directory.name))
        root.start()
        self.addCleanup(root.stop)

    def runtime(self, clock):
        rt = Mock()
        rt.stopped = False
        rt.pause.side_effect = clock.pause
        rt.capture.return_value = np.zeros((720, 1280, 3), dtype=np.uint8)
        rt.recognize.return_value = SimpleNamespace(hit=True)
        rt.context.get_node_data.return_value = {"roi": [1178, 537, 40, 20], "recognition": "OCR"}
        return rt

    def score_runtime(self, clock, values):
        rt = self.runtime(clock)
        rt.prefix, rt.mode, rt.score_reads = "Xinghai", "xinghai", []
        stream = iter(values)
        def recognize(node, *args, **kwargs):
            if node.endswith("_Score"):
                value = next(stream, None)
                if value is None:
                    return SimpleNamespace(hit=False, best_result=SimpleNamespace(text=""), all_results=[])
                item = SimpleNamespace(text=str(value), score=0.98)
                return SimpleNamespace(hit=True, best_result=item, all_results=[item])
            return SimpleNamespace(hit=False, best_result=SimpleNamespace(text=""), all_results=[])
        rt.recognize.side_effect = recognize
        return rt

    def test_score_accepts_two_equal_readings_with_only_point_four_pause(self):
        clock = Clock()
        rt = self.score_runtime(clock, [500, 500])
        self.assertEqual(DailyRun.score(rt), 500)
        self.assertEqual(rt.capture.call_count, 2)
        rt.pause.assert_called_once_with(.16)
        self.assertAlmostEqual(clock.now, .16)

    def test_score_change_requires_another_confirming_read(self):
        clock = Clock()
        rt = self.score_runtime(clock, [100, 300, 300])
        self.assertEqual(DailyRun.score(rt), 300)
        self.assertEqual(rt.capture.call_count, 3)
        self.assertAlmostEqual(clock.now, .32)

    def test_score_does_not_extend_wait_when_five_reads_disagree(self):
        clock = Clock()
        rt = self.score_runtime(clock, [100, 200, 300, 400, 500])
        self.assertIsNone(DailyRun.score(rt))
        self.assertEqual(rt.capture.call_count, 5)
        self.assertAlmostEqual(clock.now, .64)
        self.assertIn("failure_image", rt.score_reads[-1])

    def test_unreadable_score_is_not_zero(self):
        clock = Clock()
        rt = self.score_runtime(clock, [None, None, None, None, None])
        self.assertIsNone(DailyRun.score(rt))
        self.assertEqual(rt.capture.call_count, 5)

    def test_score_stops_when_pause_is_cancelled(self):
        clock = Clock()
        rt = self.score_runtime(clock, [500])
        rt.pause.return_value = False
        rt.pause.side_effect = None
        self.assertIsNone(DailyRun.score(rt))
        self.assertEqual(rt.capture.call_count, 1)

    def settled_score_runtime(self, clock, mode, *, animated=True):
        rt = self.score_runtime(clock, [])
        rt.mode = mode
        rt.prefix = "Zhaoxi" if mode == "zhaoxi" else "Xinghai"
        rt.open_page.return_value = True
        rt.open_score_page.side_effect = lambda: DailyRun.open_score_page(rt)
        rt.score.side_effect = lambda: DailyRun.score(rt)
        frame_counter = [0]
        def capture():
            frame_counter[0] += 1
            if animated and clock.now < 1.5:
                val = (frame_counter[0] * 40) % 256
                return np.full((720, 1280, 3), val, dtype=np.uint8)
            return np.zeros((720, 1280, 3), dtype=np.uint8)
        rt.capture.side_effect = capture
        def recognize(node, *args, **kwargs):
            if node.endswith("_Score"):
                item = SimpleNamespace(text="400" if clock.now < 1.5 else "500", score=0.98)
                return SimpleNamespace(hit=True, best_result=item, all_results=[item])
            return SimpleNamespace(hit=False, best_result=SimpleNamespace(text=""), all_results=[])
        rt.recognize.side_effect = recognize
        return rt

    def test_both_daily_groups_wait_before_reading_an_animated_old_score(self):
        for mode in ("zhaoxi", "xinghai"):
            clock = Clock()
            rt = self.settled_score_runtime(clock, mode, animated=True)
            with patch("action.daily_tasks.time.monotonic", side_effect=lambda: clock.now):
                self.assertEqual(DailyRun.check_group(rt), 500)
            pauses = [call.args[0] for call in rt.pause.call_args_list]
            self.assertEqual(pauses[-1], .16)
            self.assertTrue(all(p == .15 for p in pauses[:-1]))
            self.assertGreaterEqual(sum(pauses[:-1]), 1.5 - 1e-6)
            rt.open_page.assert_called_once()

    def test_settled_score_page_exits_early_when_track_is_static(self):
        clock = Clock()
        rt = self.settled_score_runtime(clock, "zhaoxi", animated=False)
        with patch("action.daily_tasks.time.monotonic", side_effect=lambda: clock.now):
            self.assertTrue(DailyRun.open_score_page(rt))
        self.assertLess(clock.now, 0.5)

    def test_final_energy_review_uses_the_same_score_wait(self):
        clock = Clock()
        rt = self.settled_score_runtime(clock, "zhaoxi", animated=True)
        rt.finish.return_value = ("main", True)
        rt.claim.return_value = True
        pending = SimpleNamespace(events=[], scans=[], source_task_id=1,
                                  score=300, energy_remaining=150, upgrade_card=None)
        with patch("action.daily_tasks.time.monotonic", side_effect=lambda: clock.now):
            self.assertTrue(DailyRun.review_after_energy(rt, pending))
        self.assertEqual(rt.events[-1]["actual_score"], 500)
        pauses = [call.args[0] for call in rt.pause.call_args_list]
        self.assertEqual(pauses[-1], .16)
        self.assertTrue(all(p == .15 for p in pauses[:-1]))
        self.assertGreaterEqual(sum(pauses[:-1]), 1.5 - 1e-6)
        rt.claim.assert_called_once()

    def test_cancelled_page_wait_does_not_read_score_or_claim(self):
        clock = Clock()
        rt = self.settled_score_runtime(clock, "xinghai", animated=True)
        rt.pause.side_effect = lambda seconds: setattr(rt, "stopped", True) or False
        with patch("action.daily_tasks.time.monotonic", side_effect=lambda: clock.now):
            self.assertIsNone(DailyRun.check_group(rt))
        rt.pause.assert_called_once_with(.15)
        rt.score.assert_not_called()
        rt.claim.assert_not_called()

    def test_standalone_claim_returns_without_animation_wait_when_no_button(self):
        rt = Mock(stopped=False)
        rt.capture.return_value = np.zeros((720, 1280, 3), dtype=np.uint8)
        with patch("action.claim_daily_rewards.Executors", return_value=rt):
            self.assertTrue(ClaimDailyRewardsAction().run(None,
                SimpleNamespace(node_name="MaaNikki_ClaimXinghaiRewards", custom_action_param={})))
        rt.capture.assert_called_once()
        rt.action.assert_not_called()
        rt.pause.assert_not_called()

    def test_all_crystal_centers_select_their_own_routes(self):
        for n, (x, y) in enumerate(CRYSTAL_CENTERS, 1):
            self.assertEqual(select_crystal_route((x/2, y/2))[0]["route"], f"xinghai_crystal_{n}")

    def test_ambiguous_neighboring_islands_are_rejected(self):
        a, b = CRYSTAL_CENTERS[6:]
        location = ((a[0]+b[0])/4, (a[1]+b[1])/4)
        self.assertIsNone(select_crystal_route(location)[0])
        self.assertIsNone(select_crystal_route((1223, 793))[0])

    def test_marker_projection_preserves_pixel_offsets(self):
        boxes = [[810, 346, 40, 40], [877, 319, 40, 40], [700, 360, 40, 40]]
        location = marker_location((1120.4, 796.2), boxes, .465)
        self.assertAlmostEqual(location[0], 1120.4+((830+897+720)/3-640)*.465)
        self.assertAlmostEqual(location[1], 796.2+((366+339+380)/3-360)*.465)

    def test_crystal_snapshot_is_retained_without_recentering_markers(self):
        clock = Clock()
        rt = self.runtime(clock)
        rt.ui.dismiss_reward.return_value = None
        rt.ui.similarity.return_value = 1.0
        rt.text.return_value = ""
        star = Starsea(rt, ROOT / "resource")
        star.crystal_view = (1164.5, 767)
        frame = rt.capture.return_value
        teleporter = Mock()
        teleporter.map_pose.return_value = ((1164.5, 767, .8, .05), 1)
        teleporter.locator.spec.bigmap_scale = .465
        star.boxes = Mock(return_value=[[630, 350, 20, 20]]*3)
        with patch("daily.starsea.time.monotonic", side_effect=lambda: clock.now):
            self.assertEqual(star.locate_crystals(teleporter), (1164.5, 767))
        self.assertIs(teleporter.last_frame, frame)
        teleporter.map_pose.assert_called_once_with(frame)
        teleporter.zoom.assert_not_called()
        teleporter.locate_map.assert_not_called()
        rt.action.assert_not_called()
        rt.ui.stable.assert_not_called()

    def test_map_recenters_on_player_then_uses_one_bounded_large_pan(self):
        clock = Clock()
        rt = self.runtime(clock)
        rt.ui.dismiss_reward.return_value = None
        rt.ui.similarity.return_value = 1.0
        rt.text.return_value = ""
        star = Starsea(rt, ROOT / "resource")
        star.crystal_view = (1164.5, 767)
        teleporter = Mock()
        teleporter.locator.spec.bigmap_scale = .465
        teleporter.map_pose.side_effect = [
            ((832, 1015, .8, .05), 1),
            ((832, 1015, .8, .05), 1),
            ((1164.5, 767, .8, .05), 1),
        ]
        star.boxes = Mock(side_effect=[[], [], [[630, 350, 20, 20]]*3])
        with patch("daily.starsea.time.monotonic", side_effect=lambda: clock.now):
            self.assertEqual(star.locate_crystals(teleporter), (1164.5, 767))
        rt.action.assert_called_once()
        self.assertEqual(rt.action.call_args.kwargs["duration"], 250)
        rt.ui.stable.assert_not_called()

    def test_partial_markers_do_not_use_map_center_as_location(self):
        clock = Clock()
        rt = self.runtime(clock)
        rt.ui.dismiss_reward.return_value = None
        rt.ui.similarity.return_value = 1.0
        rt.text.return_value = ""
        star = Starsea(rt, ROOT / "resource")
        star.crystal_view = (1164.5, 767)
        teleporter = Mock()
        teleporter.map_pose.return_value = ((1164.5, 767, .8, .05), 1)
        teleporter.locator.spec.bigmap_scale = .465
        star.boxes = Mock(return_value=[[810, 346, 40, 40], [877, 319, 40, 40]])
        with patch("daily.starsea.time.monotonic", side_effect=lambda: clock.now):
            self.assertIsNone(star.locate_crystals(teleporter))

    def test_crystal_matching_excludes_right_panel_and_uses_snapshot(self):
        rt = Mock()
        rt.ui.asset_boxes.return_value = [[500, 300, 20, 20], [1120, 120, 20, 20]]
        star = Starsea(rt, ROOT / "resource")
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        boxes = star.boxes(frame)
        self.assertIs(rt.ui.asset_boxes.call_args.kwargs["image"], frame)
        self.assertEqual(boxes, [[500, 300, 20, 20]])

    def test_pan_stays_in_terrain_for_distant_target(self):
        for dx, dy in ((1500, 400), (-1500, -900), (0, 2000), (10, 0)):
            begin, end = crystal_pan(dx, dy)
            for x, y in (begin, end):
                self.assertTrue(90 <= x <= 970)
                self.assertTrue(100 <= y <= 640)
            self.assertLessEqual((end[0]-begin[0])*dx, 0)
            self.assertLessEqual((end[1]-begin[1])*dy, 0)

    def placement_runtime(self, clock):
        rt = self.runtime(clock)
        rt.background_mode.return_value = False
        rt.foreground_task.side_effect = lambda *a, **kw: nullcontext()
        rt.ui.preserve_cursor.side_effect = lambda: nullcontext()
        rt.select_item.return_value = True
        rt.ui.wait_page.return_value = True
        rt.observe.side_effect = lambda **kwargs: nullcontext()
        rt.placement_ready.return_value = True
        rt.text.return_value = ""
        rt.hit.return_value = False
        rt._placement_controls = lambda pattern, *, image=None: Executors._placement_controls(rt, pattern, image=image)
        rt._placement_load = lambda *, image=None: Executors._placement_load(rt, image=image)
        rt._placement_confirm_button = lambda *, image=None: Executors._placement_confirm_button(rt, image=image)
        rt._try_place_angles = lambda: Executors._try_place_angles(rt)
        return rt

    def test_persistent_category_icon_does_not_abort_placement(self):
        clock = Clock()
        rt = self.placement_runtime(clock)
        rt.hit.side_effect = lambda node, **kwargs: node in ("MaaNikki_Daily_ItemCategory", "MaaNikki_MainDetected")
        rt.placement_ready.return_value = False
        with patch("daily.settings.foreground_inputs", return_value=True), \
                patch("navigation.controller.relative_camera", return_value=True), \
                patch("daily.runtime_interactions.time.monotonic", side_effect=lambda: clock.now):
            self.assertTrue(Executors.place(rt))
        rt.select_item.assert_called_once()
        self.assertEqual(rt.key.call_count, 1)

    def test_absent_cannot_place_message_does_not_mean_success(self):
        clock = Clock()
        rt = self.placement_runtime(clock)
        with patch("daily.settings.foreground_inputs", return_value=True), \
                patch("navigation.controller.relative_camera", return_value=True), \
                patch("daily.runtime_interactions.time.monotonic", side_effect=lambda: clock.now):
            self.assertFalse(Executors.place(rt))
        rt.key.assert_called_once_with("place", .3)
        rt.save_placement_failure.assert_called_once_with("placement_unconfirmed")

    def test_no_placement_control_never_submits_world_click(self):
        clock = Clock()
        rt = self.placement_runtime(clock)
        rt.ui.wait_page.return_value = False
        with patch("daily.settings.foreground_inputs", return_value=True):
            self.assertFalse(Executors.place(rt))
        rt.key.assert_not_called()

    def test_new_recover_control_confirms_object_placement(self):
        clock = Clock()
        rt = self.placement_runtime(clock)
        state = {"placed": False}
        def key(name, delay=0):
            if name == "place":
                state["placed"] = True
            return True
        rt.key.side_effect = key
        def text(roi, pattern="", **kwargs):
            if state["placed"] and "回收" in pattern:
                return "回收"
            return ""
        rt.text.side_effect = text
        with patch("daily.settings.foreground_inputs", return_value=True), \
                patch("navigation.controller.relative_camera", return_value=True), \
                patch("daily.runtime_interactions.time.monotonic", side_effect=lambda: clock.now):
            self.assertTrue(Executors.place(rt))
        rt.key.assert_called_once_with("place", .3)

    def test_persistent_cannot_place_toast_does_not_trigger_repeated_clicks(self):
        clock = Clock()
        rt = self.placement_runtime(clock)
        rt.hit.side_effect = lambda node, **kwargs: node == "MaaNikki_Daily_CantPlace"
        with patch("daily.settings.foreground_inputs", return_value=True), \
                patch("navigation.controller.relative_camera", return_value=True), \
                patch("daily.runtime_interactions.time.monotonic", side_effect=lambda: clock.now):
            self.assertFalse(Executors.place(rt))
        rt.key.assert_called_once_with("place", .3)

    def test_crown_decorative_star_is_ignored(self):
        self.assertEqual(parse_progress("*21/24"), (21, 24))
        self.assertEqual(parse_progress("★ 21 ／ 24"), (21, 24))
        for raw in ("", "25/24", "21/0", "81/90 21/24"):
            self.assertIsNone(parse_progress(raw))

    def test_crown_progress_retries_and_requires_repeatable_value(self):
        rt = Mock(stopped=False)
        rt._settle_if_report.return_value = False
        rt.ui.roi.return_value = [1029, 315, 131, 33]
        rt.read_progress.side_effect = lambda account: Crown.read_progress(rt, account)
        rt.text.side_effect = ["", "", "*21/24", "*21/24"]
        rt.require.side_effect = lambda result, message: result
        account = Mock()
        account.complete.return_value = True
        self.assertTrue(Crown.run_crown(rt, account, 21))
        self.assertEqual(rt.capture.call_count, 3)
        account.record_crown_progress.assert_called_once()
        self.assertEqual(account.record_crown_progress.call_args.args, (21, 24))
        rt.challenge.assert_not_called()


class RealmTests(unittest.TestCase):
    def test_level_failure_is_saved_before_returning_and_preserves_selected_target(self):
        rt = Mock(stopped=False)
        rt.hit.return_value = True
        rt.recognize.return_value = SimpleNamespace(hit=False, filtered_results=[])
        rt.ui.realm.return_value = True
        rt.ui.find.return_value = False
        rt.context.get_node_data.return_value = {
            "recognition": "OCR", "roi": Gameplay.REALM_LEVEL_ROI, "expected": "冲撞"}
        rt.capture.return_value = np.full((720, 1280, 3), 255, dtype=np.uint8)
        events = []
        rt.diagnostic.side_effect = lambda *a, **kw: events.append(("diagnostic", a, kw))
        rt.main.side_effect = lambda: events.append(("main",)) or True
        self.assertFalse(Gameplay(rt).realm("monster"))
        self.assertEqual([e[0] for e in events], ["diagnostic", "main"])
        _, args, kwargs = events[0]
        self.assertEqual(args[0], "realm_level")
        self.assertEqual(kwargs["details"]["expected"], "冲撞")
        self.assertEqual(kwargs["details"]["node"], "MaaNikki_Monster_Level")
        self.assertEqual(kwargs["details"]["scroll_roi"], Gameplay.REALM_SCROLL_ROI)
        rt.ui.find.assert_called_once_with(roi=Gameplay.REALM_LEVEL_ROI,
            node="MaaNikki_Monster_Level", scroll_roi=Gameplay.REALM_SCROLL_ROI, click=True)
        rt.main.assert_called_once()
        rt.click_template.assert_not_called()

    def test_stopped_level_search_does_not_capture_or_report_a_failure(self):
        rt = Mock(stopped=True)
        rt.ui.find.return_value = False
        self.assertFalse(Gameplay(rt).select_realm_level("monster", "MaaNikki_Monster_Level"))
        rt.capture.assert_not_called()
        rt.log.assert_not_called()


class MonthlyTests(unittest.TestCase):
    def runtime(self, kind="travel"):
        clock, rt = Clock(), Mock()
        state = {"kind": kind, "travel_tab": "Treasure", "travel_claimed": set(),
                 "paradise_tab": False, "paradise_claimed": False}
        rt.stopped = False
        rt.pause.side_effect = clock.pause
        rt.main.return_value = True
        rt.context.get_node_data.return_value = {"enabled": True}
        rt.ui.monthly_page.return_value = True
        rt.ui.wait_page.side_effect = lambda page, **kwargs: (
            page() if callable(page) else rt.ui.page_matches(page)
        )
        rt.ui.page_matches.side_effect = lambda node: node == (
            "MaaNikki_Monthly_ParadiseReady" if state["kind"] == "paradise" else "MaaNikki_Monthly_TravelReady")

        # Gold HSV (20, 150, 220) -> BGR approx (90, 180, 220) for selected travel tab.
        gold_frame = np.full((720, 1280, 3), 30, dtype=np.uint8)
        gold_frame[10:30, 10:50] = (90, 180, 220)
        rt.frame.return_value = gold_frame
        rt.capture.return_value = gold_frame

        def recognize(node, *args, **kwargs):
            if node in ("MaaNikki_Monthly_TaskTab", "MaaNikki_Monthly_TreasureTab"):
                selected = (
                    (node == "MaaNikki_Monthly_TaskTab" and state["travel_tab"] == "Task")
                    or (node == "MaaNikki_Monthly_TreasureTab" and state["travel_tab"] == "Treasure")
                )
                box = [10, 10, 40, 20] if selected else [100, 100, 40, 20]
                return SimpleNamespace(hit=True, box=box, best_result=SimpleNamespace(box=box))
            return SimpleNamespace(hit=False, box=None, best_result=SimpleNamespace(box=None))
        rt.recognize.side_effect = recognize

        def action(kind_name, **kwargs):
            if kind_name == "Click" and kwargs.get("target") == [100, 100, 40, 20]:
                state["travel_tab"] = "Task" if state["travel_tab"] == "Treasure" else "Treasure"
            return True
        rt.action.side_effect = action

        def enter_page(click_fn, target, **kwargs):
            if callable(target) and target():
                return True
            if not click_fn():
                return False
            return target() if callable(target) else rt.ui.page_matches(target)
        rt.ui.enter_page.side_effect = enter_page

        def click(node, **kwargs):
            if node == "MaaNikki_Monthly_ToTravel":
                state["kind"] = "travel"
            elif node == "MaaNikki_Monthly_ToParadise":
                state["kind"] = "paradise"
            elif node == "MaaNikki_Monthly_ParadiseTaskTab":
                state["paradise_tab"] = True
            elif node == "MaaNikki_Monthly_ParadiseClaim":
                state["paradise_claimed"] = True
            elif node in ("MaaNikki_Monthly_ClaimTask", "MaaNikki_Monthly_ClaimTreasure"):
                state["travel_claimed"].add(node)
            return True
        rt.click_template.side_effect = click
        rt.observe.side_effect = lambda **kwargs: nullcontext()

        def hit(node, **kwargs):
            if node in ("MaaNikki_Monthly_ClaimTask", "MaaNikki_Monthly_ClaimTreasure"):
                return node not in state["travel_claimed"]
            if node == "MaaNikki_Monthly_ParadiseClaim":
                return state["paradise_tab"] and not state["paradise_claimed"]
            if node == "MaaNikki_Monthly_ParadiseClaimEmpty":
                return state["paradise_tab"] and state["paradise_claimed"]
            if node == "MaaNikki_Monthly_ToParadise":
                return state["kind"] == "travel"
            return False
        rt.hit.side_effect = hit
        return rt, clock, state

    def test_travel_keeps_task_then_treasure_order(self):
        rt, _, _ = self.runtime()
        game = Gameplay(rt)
        game.monthly_travel_claim_return = Mock(return_value=True)
        self.assertTrue(game.monthly_rewards("travel"))
        self.assertEqual([call.args[0] for call in rt.click_template.call_args_list], [
            "MaaNikki_Monthly_ClaimTask", "MaaNikki_Monthly_ClaimTreasure"])
        self.assertEqual(game.monthly_travel_claim_return.call_count, 2)

    def test_paradise_only_claims_task_and_never_enters_treasure(self):
        rt, _, _ = self.runtime("paradise")
        game = Gameplay(rt)
        game.paradise_reward_return = Mock(return_value=True)
        self.assertTrue(game.monthly_rewards("paradise"))
        self.assertEqual([call.args[0] for call in rt.click_template.call_args_list], [
            "MaaNikki_Monthly_ParadiseTaskTab", "MaaNikki_Monthly_ParadiseClaim"])
        game.paradise_reward_return.assert_called_once()
        rt.main.assert_not_called()

    def test_paradise_dismisses_only_recognized_continue_prompt(self):
        rt, clock, _ = self.runtime("paradise")
        state = {"reward": True}
        rt.hit.side_effect = lambda node, **kwargs: state["reward"] and node == "MaaNikki_Monthly_ParadiseContinue"
        rt.ui.page_matches.side_effect = lambda node: not state["reward"]
        def dismiss(key, delay):
            self.assertEqual(key, "skip")
            state["reward"] = False
            return clock.pause(delay)
        rt.key.side_effect = dismiss
        with patch("daily.gameplay.time.monotonic", side_effect=lambda: clock.now):
            self.assertTrue(Gameplay(rt).paradise_reward_return())
        rt.key.assert_called_once_with("skip", .5)

    def test_unrecognized_paradise_reward_is_logged_before_main_recovery(self):
        rt, clock, _ = self.runtime("paradise")
        game = Gameplay(rt)
        rt.ui.page_matches.side_effect = None
        rt.ui.page_matches.return_value = False
        rt.hit.side_effect = None
        rt.hit.return_value = False
        with patch("daily.gameplay.time.monotonic", side_effect=lambda: clock.now):
            self.assertFalse(game.paradise_reward_return())
        rt.diagnostic.assert_called_once()
        self.assertEqual(rt.diagnostic.call_args.args[0], "monthly_return_unconfirmed")
        rt.key.assert_not_called()

    def test_failed_exit_is_saved_and_task_reports_failure(self):
        rt, _, _ = self.runtime("paradise")
        rt.main.return_value = False
        game = Gameplay(rt)
        game.paradise_reward_return = Mock(return_value=True)
        game.monthly_travel_claim_return = Mock(return_value=True)
        self.assertFalse(game.monthly())
        self.assertIn("monthly_exit_unconfirmed", [c.args[0] for c in rt.diagnostic.call_args_list])

    def test_paradise_honors_disabled_task_rewards_and_never_enters_treasure(self):
        rt, _, _ = self.runtime("paradise")
        rt.context.get_node_data.side_effect = lambda node: {"enabled": node.endswith("TreasureTab")}
        self.assertTrue(Gameplay(rt).monthly_rewards("paradise"))
        rt.click_template.assert_not_called()

    def test_both_pages_are_processed_once_in_the_opened_order(self):
        travel = ["MaaNikki_Monthly_ClaimTask", "MaaNikki_Monthly_ClaimTreasure"]
        paradise = ["MaaNikki_Monthly_ParadiseTaskTab", "MaaNikki_Monthly_ParadiseClaim"]
        for kind, expected in (
                ("travel", travel+["MaaNikki_Monthly_ToParadise"]+paradise),
                ("paradise", paradise+["MaaNikki_Monthly_ToTravel"]+travel)):
            with self.subTest(kind=kind):
                rt, _, _ = self.runtime(kind)
                game = Gameplay(rt)
                game.monthly_travel_claim_return = Mock(return_value=True)
                game.paradise_reward_return = Mock(return_value=True)
                self.assertTrue(game.monthly())
                self.assertEqual([call.args[0] for call in rt.click_template.call_args_list], expected)
                rt.ui.monthly_page.assert_called_once()
                rt.main.assert_called_once()

    def test_failed_switch_records_source_page_and_does_not_claim_again(self):
        rt, _, _ = self.runtime("paradise")
        orig_click = rt.click_template.side_effect
        rt.click_template.side_effect = lambda node, **kwargs: (
            False if node == "MaaNikki_Monthly_ToTravel" else orig_click(node, **kwargs)
        )
        game = Gameplay(rt)
        game.paradise_reward_return = Mock(return_value=True)
        self.assertFalse(game.monthly())
        self.assertIn("monthly_switch_unconfirmed", [c.args[0] for c in rt.diagnostic.call_args_list])
        self.assertEqual([call.args[0] for call in rt.click_template.call_args_list].count(
            "MaaNikki_Monthly_ParadiseClaim"), 1)
        rt.main.assert_called_once()

    def test_unchanged_page_after_switch_does_not_claim_processed_page_twice(self):
        rt, _, _ = self.runtime("paradise")
        orig_click = rt.click_template.side_effect
        rt.click_template.side_effect = lambda node, **kwargs: (
            True if node == "MaaNikki_Monthly_ToTravel" else orig_click(node, **kwargs)
        )
        game = Gameplay(rt)
        game.paradise_reward_return = Mock(return_value=True)
        self.assertFalse(game.monthly())
        self.assertIn("monthly_switch_unconfirmed", [c.args[0] for c in rt.diagnostic.call_args_list])
        self.assertEqual([call.args[0] for call in rt.click_template.call_args_list].count(
            "MaaNikki_Monthly_ParadiseClaim"), 1)


if __name__ == "__main__":
    unittest.main()
