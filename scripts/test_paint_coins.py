"""Device-free paint game tests. Use the packaged templates at capture resolution."""
from contextlib import nullcontext
from datetime import datetime, timezone
import math
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from account_state import period_key
from client_config import read_json
from daily import beast_parade
from daily.paint_board import CANS, amount, budget_button, confirm_button, progress, result, template
from daily.paint_coins import ENTRY, MAX_STALLED, MAX_STEPS, STALL, WALK, PaintCoins, ScreenTimeout
from daily.divination_board import template as dialogue_template
from daily.paint_map import CITY, LANDMARKS, drag_map, locate_spire, project_pin, selection, visible_pin, zoom_level
from navigation.models import NavigationError
from navigation.teleport import Teleporter
from navigation.vision import Pose
from task_control import TaskStopped


def frame(*items):
    gray = np.zeros((720, 1280), np.uint8)
    for name, x, y in items:
        ref = template(name)
        gray[y:y+ref.shape[0], x:x+ref.shape[1]] = ref
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


def board(n, hover=False):
    im = frame(("purple", 726, 31), ("yellow", 534, 29), ("play", 1152, 686))
    im[32:53, 600:615] = np.split(template("count"), 5)[4-n][:, :, None]
    if n >= 3:
        badge = frame(("prize", 1027, 35), ("bank", 1026, 62), ("coin", 1171, 64))
        im[:, 1000:] |= badge[:, 1000:]
    if hover:
        left, top, right, bottom = CANS[n]
        for x in (left, right):
            im[top:bottom, x-1:x+2] = (80, 214, 237)
    return im


def settlement(won, retry=True):
    x, y, buttons = (658, 546, 502) if won else (553, 394, 435)
    im = frame(("won", 532, 201) if won else ("lost", 526, 283),
               ("remaining", x, y), ("coin", x+103, y+3),
               ("leave", 515, buttons), ("retry", 709, buttons))
    if not retry:
        im[buttons:buttons+34, 700:774] = 0
    return im


def ocr(value):
    return SimpleNamespace(hit=True, best_result=SimpleNamespace(text=str(value)))


def runtime(frames, balances=()):
    rt = Mock(stopped=False, _focus_generation=0)
    rt.observation_generation.return_value = 0
    rt.image_current.return_value = True
    rt.background_mode.return_value = False
    rt._seamless_background.return_value = False
    rt._use_window_input.return_value = False
    rt.pause.return_value = True
    rt.foreground_task.side_effect = AssertionError("paint task must respect the global focus mode")
    rt.input_guard.return_value = nullcontext(Mock())
    rt.finish.return_value = ("main", True)
    rt.capture.side_effect = frames
    rt.recognize.side_effect = [ocr(value) for value in balances]
    return rt


def draw(n, after):
    return [board(n)]*2 + [board(n, hover=True)] + [after]*2


def win(n):
    frames = []
    for i in range(n):
        frames += draw(i, board(i+1))
    confirm = frame(("question", 451, 315), ("confirm", 710, 441))
    return frames + [board(n)]*2 + [confirm]*2 + [settlement(True)]*4 + [frame()]*2


def city(dx=0, dy=0, *, marker=True, level=3):
    im = frame(("city", 1085, 61))
    x = (85, 126, 167, 209)[level-1]
    im[690:697, x-10:x+10] = (78, 156, 215)
    for (x, y), ref in zip(LANDMARKS, np.split(template("streets"), len(LANDMARKS))):
        x, y = x+dx, y+dy
        if 39 <= x <= 1241 and 36 <= y <= 684:
            im[y-36:y+36, x-39:x+39] = ref[:, :, None]
    if marker and 16 <= 216+dy <= 704:
        im[202+dy:231+dy, 689+dx:711+dx] = template("alley_pin")[:, :, None]
    return im


class TaskTests(unittest.TestCase):
    def test_opt_in_on_both_desktop_controllers(self):
        interface = read_json(ROOT / "interface.json")
        self.assertEqual(interface["import"].count("tasks/PaintCoins.json"), 1)
        task, = read_json(ROOT / "tasks/PaintCoins.json")["task"]
        self.assertEqual(task["entry"], ENTRY)
        self.assertFalse(task["default_check"])
        self.assertCountEqual(task["controller"], ["nikki_windows", "nikki_macos"])

    def test_invalid_settings_do_not_start_a_weekly_run(self):
        for options in ({"target": 5}, {"limit": "1"}, {"limit": 2}):
            with self.assertRaises(ValueError):
                PaintCoins(Mock(), options)


class MapTests(unittest.TestCase):
    def test_leave_verified_beast_menu_before_starting_paint(self):
        menu = frame()
        with np.load(beast_parade.MENU_REFERENCE) as tiles:
            for name in ("menu", "normal"):
                x, y = beast_parade.MENU_ORIGINS[name]
                tile = tiles[name]
                h, w = tile.shape
                menu[y:y+h, x:x+w] = tile[:, :, None]
        for returned in (True, False):
            rt = runtime([menu]*2)
            rt.hit.return_value = False
            rt.main.return_value = returned
            game = PaintCoins(rt, {})
            with patch("daily.paint_coins.AccountState.for_runtime") as account, \
                    patch.object(game, "enter", return_value=0) as enter, \
                    patch.object(game, "play", return_value=1000):
                account.return_value.load.return_value = {"observations": {}}
                self.assertEqual(game.run(), returned)
                rt.main.assert_called_once()
                if returned:
                    self.assertEqual(enter.call_args.args[:2], ("world", None))
                else:
                    enter.assert_not_called()
                    account.assert_not_called()

    def test_beast_title_alone_does_not_trigger_exit(self):
        im = frame()
        with np.load(beast_parade.MENU_REFERENCE) as tiles:
            x, y = beast_parade.MENU_ORIGINS["menu"]
            tile = tiles["menu"]
            im[y:y+tile.shape[0], x:x+tile.shape[1]] = tile[:, :, None]
        rt = runtime([im])
        rt.hit.return_value = False
        game = PaintCoins(rt, {})
        game.capture()
        self.assertIsNone(game.entry(game.gray))
        rt.main.assert_not_called()

    def test_project_after_pan_and_require_pin(self):
        for dx, dy in ((-103, -370), (0, 0), (-68, 42)):
            im = city(dx, dy)
            point = (700+dx, 216+dy)
            gray = im[:, :, 0]
            self.assertEqual(project_pin(gray), point)
            self.assertEqual(visible_pin(im, gray), point if point[1] > 0 else None)
        im = city(marker=False)
        self.assertIsNone(visible_pin(im, im[:, :, 0]))
        im[:540] = 0  # One landmark cannot locate a map.
        self.assertIsNone(project_pin(im[:, :, 0]))

    def test_zoom_and_city_header_required(self):
        for level in range(1, 5):
            im = city(level=level)
            self.assertEqual(zoom_level(im), level)
            if level != 3:
                self.assertIsNone(visible_pin(im, im[:, :, 0]))
        im = city()
        im[:90] = 0
        self.assertIsNone(visible_pin(im, im[:, :, 0]))
        im[690:697, 76:94] = (78, 156, 215)
        self.assertIsNone(zoom_level(im))

    def test_translucent_alley_row_requires_name_and_spire_on_same_line(self):
        gray = frame(("city_row", 851, 373))[:, :, 0]
        gray[373:397, 851:901] = 45  # Map marker obscures 地下·.
        self.assertIsNone(selection(gray))
        icon = cv2.resize(template("alley_pin"), (17, 23))
        gray[421:444, 821:838] = icon
        self.assertIsNone(selection(gray))
        gray[373:396, 821:838] = icon
        self.assertEqual(selection(gray), ("map", (910, 385)))
        gray[373:397, 901:970] = 45
        self.assertIsNone(selection(gray))

    def test_cross_region_relocates_after_drag_and_confirms_landing(self):
        row = frame(("city_row", 851, 373))
        detail = frame(("spire", 142, 531), ("teleport", 1052, 656))
        frames = ([frame()]*2 + [city(level=4)]*2 + [city(-103, -370)]*4
                  + [city(-68, 42)]*2 + [row]*2 + [detail]*2 + [frame()]*2)
        rt = runtime(frames)
        with patch.object(Teleporter, "region") as region, patch.object(Teleporter, "exit_layer_view"), \
                patch("daily.paint_coins.nearby_pose", side_effect=[None]*5 + [True, None, True]):
            self.assertEqual(PaintCoins(rt, {}).travel("world", None, Mock(), Mock()), "spire")
        region.assert_called_once_with(CITY, reselect=True)
        actions = rt.action.call_args_list
        self.assertEqual(actions[1].args, ("TouchMove",))
        self.assertEqual(actions[1].kwargs["target"], actions[2].kwargs["begin"])
        self.assertEqual(actions[2].args, ("Swipe",))
        self.assertEqual(actions[2].kwargs["duration"], 300)
        rt.ui.stable.assert_called_with(threshold=.995, seconds=1.5, roi=[300, 120, 650, 480])
        self.assertEqual([c.kwargs["target"] for c in actions if c.args == ("Click",)],
                         [[41, 693], [632, 258], [910, 385], [1084, 673]])

    def test_stalled_swipe_changes_start_and_drags_in_steps(self):
        rt = runtime([city(-103, -370)]*6 + [city(-68, 42)]*2)
        inputs = Mock(mac=None)
        with patch.object(Teleporter, "region"), patch.object(Teleporter, "exit_layer_view"):
            self.assertEqual(locate_spire(PaintCoins(rt, {}), Mock(), inputs), (632, 258))
        actions = rt.action.call_args_list
        self.assertEqual([c.args[0] for c in actions], ["TouchMove", "Swipe"] + ["TouchMove"]*21)
        self.assertNotEqual(actions[0].kwargs["target"], actions[2].kwargs["target"])
        self.assertEqual(actions[2].kwargs["target"], [612, 196])
        self.assertEqual(actions[-1].kwargs["target"], [646, 570])
        inputs.mouse_down.assert_called_once_with(0)
        inputs.release_mouse.assert_called_once_with(0)
        self.assertTrue(any("实际位移 (0, 0)" in c.args[0] for c in rt.log.call_args_list))

    def test_macos_retries_swipe_through_controller(self):
        rt = runtime([city(-103, -370)])
        inputs = Mock(mac=object())
        game = PaintCoins(rt, {})
        game.capture()
        drag_map(game, Teleporter(rt, Mock(), inputs=inputs), (597, -154), 1)
        self.assertEqual([c.args[0] for c in rt.action.call_args_list], ["TouchMove", "Swipe"])
        self.assertEqual(rt.action.call_args.kwargs["begin"], [612, 196])
        inputs.mouse_down.assert_not_called()

    def test_final_pan_is_observed(self):
        frames = [city(-103, -370)]*4
        for dy in (-300, -240, -140, 0):
            frames += [city(-103, dy)]*2
        rt = runtime(frames)
        with patch.object(Teleporter, "region"), patch.object(Teleporter, "exit_layer_view"):
            self.assertEqual(locate_spire(PaintCoins(rt, {}), Mock(), Mock()), (597, 216))
        self.assertEqual(sum(c.args == ("Swipe",) for c in rt.action.call_args_list), 4)

    def test_stall_limit_and_window_input_no_global_button(self):
        rt = runtime([city(-103, -370)]*10)
        rt._use_window_input.return_value = True
        inputs = Mock(mac=None)
        with patch.object(Teleporter, "region"), patch.object(Teleporter, "exit_layer_view"):
            with self.assertRaisesRegex(NavigationError, "未见明显位移"):
                locate_spire(PaintCoins(rt, {}), Mock(), inputs)
        self.assertEqual([c.args for c in rt.action.call_args_list], [("Swipe",)]*3)
        self.assertEqual(len({tuple(c.kwargs["begin"]) for c in rt.action.call_args_list}), 3)
        inputs.mouse_down.assert_not_called()

    def test_drag_releases_mouse_on_interruption(self):
        for error in (TaskStopped("stop"), RuntimeError("focus")):
            rt = runtime([city(-103, -370)])
            game = PaintCoins(rt, {})
            game.capture()
            inputs = Mock(mac=None)
            rt.action.side_effect = [True, True, error]
            with self.assertRaises(type(error)):
                drag_map(game, Teleporter(rt, Mock(), inputs=inputs), (597, -154), 1)
            inputs.mouse_down.assert_called_once_with(0)
            inputs.release_mouse.assert_called_once_with(0)
            rt.ui.stable.assert_not_called()

    def test_focus_changed_during_hover_does_not_press(self):
        rt = runtime([city(-103, -370)])
        game = PaintCoins(rt, {})
        game.capture()
        rt.image_current.side_effect = [True, False]
        inputs = Mock(mac=None)
        with self.assertRaisesRegex(NavigationError, "画面已切换"):
            drag_map(game, Teleporter(rt, Mock(), inputs=inputs), (597, -154), 1)
        inputs.mouse_down.assert_not_called()
        self.assertEqual([c.args for c in rt.action.call_args_list], [("TouchMove",)])

    def test_nearby_start_skips_map(self):
        for place, poses in (("npc", [True, True]), ("spire", [None, True]*2)):
            rt = runtime([frame()]*2)
            with patch("daily.paint_coins.nearby_pose", side_effect=poses):
                self.assertEqual(PaintCoins(rt, {}).travel("world", None, Mock(), Mock()), place)
            rt.ui.open_map.assert_not_called()
            rt.action.assert_not_called()

    def test_ambiguous_icons_or_mismatched_detail_do_not_teleport(self):
        im = city(marker=False)
        im[202:231, 739:761] = template("alley_pin")[:, :, None]
        rt = runtime([im]*4)
        with patch.object(Teleporter, "region"), patch.object(Teleporter, "exit_layer_view"):
            with self.assertRaisesRegex(NavigationError, "流转之柱"):
                locate_spire(PaintCoins(rt, {}), Mock(), Mock())
        rt.action.assert_not_called()
        self.assertIsNone(selection(frame(("teleport", 1052, 656))[:, :, 0]))
        self.assertIsNone(selection(frame(("spire", 142, 531))[:, :, 0]))

    def test_swallowed_click_rechecks_pin_before_retry(self):
        for same in (True, False):
            rt = runtime([city(), city(marker=same)])
            game = PaintCoins(rt, {})
            game.capture()
            with patch.object(game, "wait", side_effect=[ScreenTimeout("slow"), ("map", (910, 385))]):
                if same:
                    self.assertEqual(game.select_destination("pin", (700, 216)), ("map", (910, 385)))
                else:
                    with self.assertRaises(ScreenTimeout):
                        game.select_destination("pin", (700, 216))
            self.assertEqual(rt.action.call_count, 2 if same else 1)


class StallTests(unittest.TestCase):
    @staticmethod
    def _mock_locator():
        locator = Mock()
        locator.spec = SimpleNamespace(position_score_floor=None)
        return locator

    def test_clear_corners_and_hand_off_both_sides_of_stall(self):
        # Even the near edges of the arrival circles must clear the obstructions.
        crates, stairs = WALK.points[2], WALK.points[4]
        self.assertLess(crates.x + crates.radius, 129)
        self.assertLess(stairs.x + stairs.radius, 114.5)
        end = WALK.points[-1]
        self.assertLessEqual(math.hypot(end.x - STALL.x, end.y - STALL.y) + end.radius, 4)
        for x, y in ((101.9, 145.2), (102.3, 145.8), (102.4, 147.7),
                     (103.92, 148.88), (104.8, 149.3), (106.72, 148.03)):
            self.assertLessEqual(math.hypot(end.x - x, end.y - y), end.radius)

    def test_table_side_keeps_direction_until_right_hand_prompt(self):
        # Two manual approaches with the camera facing west. A partial step
        # near the old target must not send the character back to the stairs.
        for start, partial, finish in (
                ((103.92, 148.88), (104.47, 148.72), (106.72, 148.03)),
                ((103.72, 149.07), (104.47, 148.78), (106.17, 148.28))):
            images = [frame()]*4
            ref = dialogue_template("talk")
            for x, y in ((938, 383), (945, 341)):
                im = frame()
                im[y:y+ref.shape[0], x:x+ref.shape[1]] = ref[:, :, None]
                images.append(im)
            rt = runtime(images)
            rt.text.return_value = ""
            locator = self._mock_locator()
            locator.locate.side_effect = [Pose(x, y, .95, .1, 254, 1)
                                          for x, y in (start, partial, finish) for _ in range(2)]
            PaintCoins(rt, {}).approach(locator)
            self.assertEqual([call.args[0] for call in rt.hold.call_args_list], ["backward"]*2)
            self.assertTrue(all(.12 <= call.args[1] <= .22 for call in rt.hold.call_args_list))
            rt.key.assert_called_once_with("interact", .4)

    def test_first_dialogue_on_left_stops_without_repositioning(self):
        images = []
        ref = dialogue_template("talk")
        for x, y in ((296, 331), (270, 339)):
            im = frame()
            im[y:y+ref.shape[0], x:x+ref.shape[1]] = ref[:, :, None]
            images.append(im)
        rt = runtime(images)
        rt.text.return_value = ""
        locator = self._mock_locator()
        locator.locate.return_value = Pose(101.9, 145.2, .98, .1, None, 0)
        PaintCoins(rt, {}).approach(locator)
        rt.key.assert_called_once_with("interact", .4)
        rt.hold.assert_not_called()
        rt.text.assert_not_called()

    def test_bottom_edge_prompt_at_counter_stops_before_moving(self):
        im = frame()
        talk = dialogue_template("talk")
        im[644:644+talk.shape[0], 324:324+talk.shape[1]] = talk[:, :, None]
        # Close-up label; at the outer edge of the stall a name is required.
        im[210:246, 238:334] = cv2.resize(template("name"), (96, 36))[:, :, None]
        for x in (104.2, 109.0):
            rt = runtime([im]*2)
            rt.text.return_value = ""
            locator = self._mock_locator()
            locator.locate.return_value = Pose(x, 150.3, .94, .09, 204, 1)
            PaintCoins(rt, {}).approach(locator)
            rt.key.assert_called_once_with("interact", .4)
            rt.hold.assert_not_called()
            rt.text.assert_not_called()

    def test_bottom_prompt_ocr_fallback_and_distant_name_guard(self):
        locator = self._mock_locator()
        locator.locate.return_value = Pose(104.2, 150.3, .94, .09, 204, 1)
        rt = runtime([frame()]*2)
        rt.text.return_value = "对话"
        PaintCoins(rt, {}).approach(locator)
        self.assertEqual(rt.text.call_args.args[0], [0, 0, 1280, 720])
        rt.key.assert_called_once_with("interact", .4)
        locator.locate.return_value = Pose(109, 150.3, .94, .09, 204, 1)
        rt = runtime([frame()]*2 + [TaskStopped("stop")])
        rt.text.return_value = "对话"
        with self.assertRaises(TaskStopped):
            PaintCoins(rt, {}).approach(locator)
        rt.key.assert_not_called()

    def test_correct_on_each_side_then_stop_on_prompt(self):
        for x, y, heading, key in ((102.5, 144, 180, "forward"), (103.7, 149.4, 79, "forward"),
                                   (103.7, 149.4, 0, "right"), (102.5, 144, 0, "backward")):
            rt = runtime([frame()]*4)
            rt.text.side_effect = ["", "", "对话", "对话"]
            locator = self._mock_locator()
            locator.locate.return_value = Pose(x, y, .98, .1, heading, 1)
            PaintCoins(rt, {}).approach(locator)
            self.assertEqual(rt.hold.call_count, 1)
            self.assertEqual(rt.hold.call_args.args[0], key)
            self.assertLessEqual(rt.hold.call_args.args[1], .22)
            rt.key.assert_called_once_with("interact", .4)

    def test_slow_background_approach_continues_past_six_steps(self):
        # Six logged positions, followed by the recording's starting point
        # and the two positions on either side of the prompt boundary.
        trace = [(103.2, 146.7), (103.1, 146.4), (103.2, 146.7), (103.4, 147.3),
                 (103.5, 147.7), (103.7, 148.3), (103.92, 148.88), (104.47, 148.72),
                 (105.08, 148.57)]
        rt = runtime([frame()] * (2 * len(trace)))
        rt.background_mode.return_value = rt._seamless_background.return_value = True
        rt.text.side_effect = [""] * (2 * (len(trace) - 1)) + ["对话", "对话"]
        locator = self._mock_locator()
        locator.locate.side_effect = [Pose(x, y, .95, .1, 254, 1) for x, y in trace for _ in range(2)]
        PaintCoins(rt, {}).approach(locator)
        self.assertEqual(rt.hold.call_count, len(trace) - 1)
        self.assertEqual([c.args[0] for c in rt.hold.call_args_list[-2:]], ["backward", "backward"])
        rt.key.assert_called_once_with("interact", .4)

    def test_moving_without_prompt_has_a_hard_limit(self):
        rt = runtime([frame()] * 50)
        rt.text.return_value = ""
        locator = self._mock_locator()
        locator.locate.side_effect = lambda *a, **kw: Pose(102.7 + .15 * rt.hold.call_count,
                                                          148.5, .97, .1, 254, 1)
        with patch("daily.paint_coins.time.monotonic", side_effect=lambda: rt.capture.call_count * .2):
            with self.assertRaises(NavigationError):
                PaintCoins(rt, {}).approach(locator)
        self.assertEqual(rt.hold.call_count, MAX_STEPS)
        rt.key.assert_not_called()

    def test_stuck_changes_approach_and_limits_movement(self):
        rt = runtime([frame()]*16)
        rt.text.return_value = ""
        locator = self._mock_locator()
        locator.locate.return_value = Pose(103.7, 149.4, .98, .1, 79, 1)
        with patch("daily.paint_coins.time.monotonic", side_effect=range(17)):
            with self.assertRaises(NavigationError):
                PaintCoins(rt, {}).approach(locator)
        self.assertEqual(rt.hold.call_count, MAX_STALLED)
        keys = [c.args[0] for c in rt.hold.call_args_list]
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[1], keys[2])
        self.assertEqual(keys[2], keys[3])
        rt.key.assert_not_called()

    def test_ignore_unrelated_npc_and_unreliable_minimap(self):
        for pose in (Pose(158.8, 119.2, .99, .1, 261, 1),
                     Pose(102, 145, .55, .1, 201, 1, False),
                     Pose(104.7, 141.4, .97, .1, 201, 1)):
            rt = runtime([frame()]*20)
            rt.text.return_value = "对话"
            locator = self._mock_locator()
            locator.locate.return_value = pose
            with patch("daily.paint_coins.time.monotonic", side_effect=range(21)):
                with self.assertRaises(NavigationError):
                    PaintCoins(rt, {}).approach(locator)
            rt.key.assert_not_called()
            rt.hold.assert_not_called()


class BackgroundTests(unittest.TestCase):
    def background(self, frames, balances=()):
        stream = iter(frames)
        rt = runtime(stream, balances)
        rt.background_mode.return_value = True
        rt._seamless_background.return_value = True
        rt._use_window_input.return_value = True
        rt.capture_parked.side_effect = stream
        return rt

    def test_retry_and_cash_out_without_foreground(self):
        lost = settlement(False)
        frames = [board(0)]*2 + draw(0, lost) + [lost]*2 + [board(0)]*2 + win(4)
        rt = self.background(frames, [2500, 2500, 1000, 0, 0])
        self.assertTrue(PaintCoins(rt, {}).run())
        points = [(650, 427), (650, 427), (758, 289), (893, 288), (808, 430)]
        self.assertEqual([c.args[0] for c in rt.capture_parked.call_args_list], points)
        self.assertEqual([tuple(c.kwargs["target"]) for c in rt.action.call_args_list
                          if not c.kwargs["ui_click"]], points)
        self.assertTrue(all(c.args == ("Click",) and c.kwargs["focus_generation"] is None
                            for c in rt.action.call_args_list))
        rt.hold.assert_called_once_with(27, 1.35)
        rt.foreground_task.assert_not_called()

    def test_no_click_without_background_highlight(self):
        rt = self.background([board(0)]*9)
        with self.assertRaisesRegex(NavigationError, "高亮"):
            PaintCoins(rt, {}).choose_can(0)
        self.assertEqual(rt.capture_parked.call_count, 3)
        rt.action.assert_not_called()

    def test_counter_changed_while_cursor_borrowed(self):
        rt = self.background([board(0)]*2 + [board(1, hover=True)] + [board(1)]*2)
        self.assertEqual(PaintCoins(rt, {}).choose_can(0), 1)
        rt.action.assert_not_called()

    def test_focus_switch_can_retry_hover_in_foreground(self):
        rt = self.background([board(0)]*5 + [board(0, hover=True)] + [board(1)]*2)
        rt._use_window_input.side_effect = [True, False]
        self.assertEqual(PaintCoins(rt, {}).choose_can(0), 1)
        rt.capture_parked.assert_called_once()
        self.assertEqual([c.args for c in rt.action.call_args_list], [("TouchMove",), ("Click",)])

    def test_pause_invalidates_background_hover(self):
        rt = self.background([board(0)]*2 + [board(0, hover=True)])
        rt.observation_generation.side_effect = [0, 0, 0, 0, 1]
        with self.assertRaisesRegex(NavigationError, "画面已切换"):
            PaintCoins(rt, {}).choose_can(0)
        rt.action.assert_not_called()

    def test_stop_on_background_capture(self):
        rt = self.background([board(0)]*2 + [TaskStopped("stopped")])
        with self.assertRaises(TaskStopped):
            PaintCoins(rt, {}).choose_can(0)
        rt.action.assert_not_called()

    def test_background_mode_while_focused_never_holds_physical_button(self):
        rt = self.background([city(-103, -370)])
        rt._use_window_input.return_value = False
        inputs = Mock(mac=None)
        game = PaintCoins(rt, {})
        game.capture()
        drag_map(game, Teleporter(rt, Mock(), inputs=inputs), (597, -154), 1)
        inputs.mouse_down.assert_not_called()
        self.assertEqual(rt.action.call_args.args, ("Swipe",))

    def test_normal_foreground_keeps_input_generation(self):
        rt = runtime(draw(0, board(1)))
        rt._focus_generation = 7
        self.assertEqual(PaintCoins(rt, {}).choose_can(0), 1)
        self.assertEqual([c.kwargs["focus_generation"] for c in rt.action.call_args_list], [7, 7])
        rt.capture_parked.assert_not_called()


class PromptRetryTests(unittest.TestCase):
    def setUp(self):
        self.choice = frame(("npc", 333, 525), ("start", 830, 360))
        self.confirm = frame(("question", 451, 315), ("confirm", 710, 441))
        self.won = settlement(True)
        self.new = board(0)

    def run_prompt(self, start, after, *, error=None, stale=False):
        before = [self.choice]*2 if start else [board(4)]*2 + [self.confirm]*2
        rt = runtime(before + after)
        rt.text.return_value = ""
        if stale:
            rt.image_current.side_effect = lambda image: rt.capture.call_count <= len(before)
        game = PaintCoins(rt, {})

        def run():
            if start:
                self.assertEqual(game.enter("dialogue", None, None), 0)
            else:
                self.assertTrue(game.cash_out(4).won)

        # Advance one second per capture, independently of recognition speed.
        with patch("daily.paint_coins.time.monotonic", side_effect=lambda: rt.capture.call_count):
            if error:
                with self.assertRaises(error):
                    run()
            else:
                run()
        if not start:
            rt.hold.assert_called_once_with(27, 1.35)
        return rt

    def test_swallowed_prompt_clicks_retry_only_same_button(self):
        for start, prompt, dest in ((True, self.choice, self.new), (False, self.confirm, self.won)):
            for unchanged, clicks in ((1, 1), (3, 1), (4, 2), (8, 3)):
                with self.subTest(start=start, unchanged=unchanged):
                    rt = self.run_prompt(start, [prompt]*unchanged + [dest]*2)
                    self.assertEqual(rt.action.call_count, clicks)
                    self.assertTrue(all(c == rt.action.call_args_list[0] for c in rt.action.call_args_list))

    def test_changed_or_incomplete_prompt_cancels_pending_retry(self):
        for start, prompt, changed, dest in (
                (True, self.choice, frame(("start", 830, 360)), self.new),
                (True, self.choice, frame(("npc", 333, 525), ("start", 860, 360)), self.new),
                (False, self.confirm, frame(("confirm", 710, 441)), self.won),
                (False, self.confirm, frame(("question", 451, 315), ("confirm", 690, 441)), self.won)):
            rt = self.run_prompt(start, [prompt]*3 + [changed]*2 + [prompt] + [dest]*2)
            self.assertEqual(rt.action.call_count, 1)

    def test_prompt_retry_limit_and_stop(self):
        for start, prompt in ((True, self.choice), (False, self.confirm)):
            rt = self.run_prompt(start, [prompt]*25, error=ScreenTimeout)
            self.assertEqual(rt.action.call_count, 3)
            rt = self.run_prompt(start, [prompt]*3 + [TaskStopped("stop")], error=TaskStopped)
            self.assertEqual(rt.action.call_count, 1)
            rt = self.run_prompt(start, [prompt]*4, error=NavigationError, stale=True)
            self.assertEqual(rt.action.call_count, 1)

    def test_dialogue_after_start_does_not_restart(self):
        line = frame(("npc", 333, 525))
        rt = self.run_prompt(True, [line]*2 + [self.choice]*2 + [self.new]*2)
        self.assertEqual(rt.action.call_count, 1)
        rt.key.assert_called_once_with("interact", .4)

    def _scaled_confirm_frame(self, sx, sy=None, *, truncate=None, x0=454, second_line=True):
        ref = template("question")
        bg = int(np.median(ref[:3, :]))
        sy = sx if sy is None else sy
        interp = cv2.INTER_AREA if min(sx, sy) < 1.0 else cv2.INTER_LINEAR
        src = ref if truncate is None else ref[:, :truncate]
        scaled = cv2.resize(
            src,
            (int(round(src.shape[1] * sx)), int(round(src.shape[0] * sy))),
            interpolation=interp,
        )
        im = frame(("confirm", 710, 441))
        gray = im[:, :, 0]
        gray[292:365, 423:855] = bg
        gray[315:315+scaled.shape[0], x0:x0+scaled.shape[1]] = scaled
        if second_line:
            gray[344:360, x0:x0+38] = 115
        return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)

    def test_confirm_button_tolerates_font_scale_and_second_line_wrap(self):
        # Isotropic scaling across 0.95..1.05 with wrapped second line.
        for scale in (0.95, 0.98, 1.0, 1.02, 1.05):
            with self.subTest(kind="isotropic", scale=scale):
                im = self._scaled_confirm_frame(scale)
                self.assertEqual(confirm_button(im[:, :, 0]), (743, 456))

        # Horizontal-only font-advance scaling (the #45 failure mode).
        for sx in (0.96, 0.98, 1.02, 1.04):
            with self.subTest(kind="horizontal", sx=sx):
                im = self._scaled_confirm_frame(sx, 1.0)
                self.assertEqual(confirm_button(im[:, :, 0]), (743, 456))

        # Earlier wrap leaving only the first clause on line 1 (re-centered horizontally).
        for scale, x0 in ((0.98, 454), (1.0, 535), (1.02, 535)):
            with self.subTest(kind="truncated_wrap", scale=scale, x0=x0):
                im = self._scaled_confirm_frame(scale, truncate=201, x0=x0)
                self.assertEqual(confirm_button(im[:, :, 0]), (743, 456))

    def test_cash_out_accepts_scaled_wrapped_confirm_dialog(self):
        scaled_confirm = self._scaled_confirm_frame(0.98, 1.0, truncate=201)
        rt = runtime([board(4)]*2 + [scaled_confirm]*2 + [self.won]*2)
        self.assertTrue(PaintCoins(rt, {}).cash_out(4).won)
        self.assertEqual([c.kwargs["target"] for c in rt.action.call_args_list], [[743, 456]])

    def test_confirm_button_rejects_partial_or_misaligned_question(self):
        ref = template("question")
        bg = int(np.median(ref[:3, :]))

        def make_dialog(*placements, with_confirm=True):
            im = frame(("confirm", 710, 441)) if with_confirm else frame()
            gray = im[:, :, 0]
            gray[292:365, 423:855] = bg
            for piece, x, y in placements:
                gray[y:y+piece.shape[0], x:x+piece.shape[1]] = piece
            return gray

        seg1, seg2 = ref[:, :101], ref[:, 100:201]
        # Missing second segment or missing first segment.
        self.assertIsNone(confirm_button(make_dialog((seg1, 451, 315))))
        self.assertIsNone(confirm_button(make_dialog((seg2, 551, 315))))
        # Valid question without confirm button.
        self.assertIsNone(confirm_button(make_dialog((ref, 451, 315), with_confirm=False)))
        # Swapped horizontal order on the same row (dx = -100).
        self.assertIsNone(confirm_button(make_dialog((seg2, 451, 315), (seg1, 551, 315))))
        # Horizontal spacing out of bounds (too narrow / too wide).
        self.assertIsNone(confirm_button(make_dialog((seg1, 451, 315), (seg2, 526, 315))))
        self.assertIsNone(confirm_button(make_dialog((seg1, 451, 315), (seg2, 581, 315))))
        # Vertical misalignment (dy = 35).
        self.assertIsNone(confirm_button(make_dialog((seg1, 451, 300), (seg2, 551, 335))))
        # Budget-limit popup shares the same confirm button but must not match confirm_button.
        budget_prompt = frame(("budget_limit", 592, 217), ("bank", 1026, 62), ("confirm", 710, 441))
        self.assertIsNone(confirm_button(budget_prompt[:, :, 0]))


class BudgetLimitTests(unittest.TestCase):
    def setUp(self):
        self.items = (("budget_limit", 592, 217), ("bank", 1026, 62), ("confirm", 710, 441))
        self.prompt = frame(*self.items)
        self.won = settlement(True)  # Retry is visible even when the balance is zero.

    def test_requires_title_budget_and_confirmation(self):
        self.assertEqual(budget_button(self.prompt[:, :, 0]), (743, 456))
        for missing in self.items:
            im = frame(*(item for item in self.items if item != missing))
            self.assertIsNone(budget_button(im[:, :, 0]))
        self.assertIsNone(budget_button(self.won[:, :, 0]))

    def test_budget_runs_out_on_draw_in_background(self):
        for hits, budget in ((3, 1000), (4, 2500)):
            with self.subTest(hits=hits):
                lost = settlement(False)
                frames = [frame()]*2 + draw(0, lost) + [lost]*2 + [board(0)]*2
                for i in range(hits):
                    frames += draw(i, self.prompt if i == hits-1 else board(i+1))
                frames += [self.won]*4 + [frame()]*2
                stream = iter(frames)
                rt = runtime(stream, [budget]*2 + ([1000] if hits == 4 else []) + [0, 0])
                rt.background_mode.return_value = rt._seamless_background.return_value = True
                rt._use_window_input.return_value = True
                rt.capture_parked.side_effect = stream
                game = PaintCoins(rt, {})
                data = {"observations": {}}
                with patch("daily.paint_coins.AccountState.for_runtime") as account, \
                        patch.object(game, "enter", return_value=0):
                    account.return_value.load.return_value = data
                    account.return_value.update.side_effect = lambda change: change(data)
                    self.assertTrue(game.run())
                self.assertEqual(data["observations"]["paint_completed"], period_key("paint_coins"))
                self.assertEqual([c.kwargs["target"] for c in rt.action.call_args_list if c.kwargs["ui_click"]],
                                 [[741, 452], [743, 456], [547, 519]])
                rt.hold.assert_not_called()

    def test_late_prompt_before_or_after_esc(self):
        for before, holds in (([], 0), ([board(4)]*2, 1)):
            rt = runtime(before + [self.prompt]*2 + [self.won]*4 + [frame()]*2, [0, 0])
            self.assertEqual(PaintCoins(rt, {}).play(4), 0)
            self.assertEqual(rt.hold.call_count, holds)
            self.assertEqual([c.kwargs["target"] for c in rt.action.call_args_list], [[743, 456], [547, 519]])

    def test_resume_on_prompt_and_retry_only_while_visible(self):
        for extra, clicks in ((0, 1), (3, 1), (4, 2)):
            rt = runtime([self.prompt]*(2+extra) + [self.won]*4 + [frame()]*2, [0, 0])
            with patch("daily.paint_coins.time.monotonic", side_effect=lambda: rt.capture.call_count):
                self.assertTrue(PaintCoins(rt, {}).run())
            self.assertEqual([c.kwargs["target"] for c in rt.action.call_args_list],
                             [[743, 456]]*clicks + [[547, 519]])
            rt.hold.assert_not_called()

    def test_inconsistent_result_never_retries(self):
        for won in (True, False):
            rt = runtime([self.prompt]*2 + [settlement(won)]*4, [1000, 1000])
            self.assertFalse(PaintCoins(rt, {}).run())
            self.assertEqual([c.kwargs["target"] for c in rt.action.call_args_list], [[743, 456]])
            rt.finish.assert_not_called()


class PaintTests(unittest.TestCase):
    def test_read_counter(self):
        for n in range(5):
            gray = board(n)[:, :, 0].copy()
            self.assertEqual(progress(gray), n)
            gray[31:54, 726:751] = 0
            self.assertIsNone(progress(gray))
        gray = board(3)[:, :, 0].copy()
        gray[:90, 1000:] = 0
        self.assertIsNone(progress(gray))

    def test_budget(self):
        rt = runtime([], ["30,000", "0", "30001", "100O", "00", "-1"])
        self.assertEqual([amount(rt, None, (0, 0, 54, 24)) for _ in range(6)],
                         [30000, 0, None, None, None, None])

    def test_loss_retry_four_then_zero(self):
        lost = settlement(False)
        frames = [board(0)]*2 + draw(0, lost) + [lost]*2 + [board(0)]*2 + win(4)
        rt = runtime(frames, [2500, 2500, 1000, 0, 0])
        self.assertTrue(PaintCoins(rt, {}).run())
        targets = [call.kwargs["target"] for call in rt.action.call_args_list if call.args == ("Click",)]
        self.assertEqual(targets, [[650, 427], [741, 452], [650, 427], [758, 289],
                                   [893, 288], [808, 430], [743, 456], [547, 519]])
        rt.hold.assert_called_once_with(27, 1.35)
        rt.finish.assert_called_once()

    def test_three_only_and_final_partial(self):
        for config, readings in (({"target": 3, "limit": 1}, [28500, 28500]), ({}, [0, 0, 0])):
            rt = runtime([board(0)]*2 + win(3), readings)
            self.assertTrue(PaintCoins(rt, config).run())
            self.assertEqual(sum(c.args == ("TouchMove",) for c in rt.action.call_args_list), 3)

    def test_single_loss_exits_without_retry(self):
        lost = settlement(False)
        rt = runtime([board(0)]*2 + draw(0, lost) + [lost]*2 + [frame()]*2, [30000]*2)
        self.assertTrue(PaintCoins(rt, {"limit": 1}).run())
        self.assertEqual(rt.action.call_args.kwargs["target"], [547, 452])

    def test_empty_budget_with_single_centered_exit(self):
        im = settlement(True, retry=False)
        im[502:536, 608:672] = im[502:536, 515:579]
        im[502:536, 515:579] = 0
        rt = runtime([im]*4 + [frame()]*2, [0, 0])
        self.assertTrue(PaintCoins(rt, {}).run())
        self.assertEqual(rt.action.call_args.kwargs["target"], [640, 519])

    def test_unchanged_retry_click_is_bounded(self):
        lost = settlement(False)
        rt = runtime([lost]*10 + [board(0)]*2, [30000])
        game = PaintCoins(rt, {})
        game.capture()
        with patch("daily.paint_coins.time.monotonic", side_effect=range(24)):
            self.assertEqual(game.retry(result(game.gray), 30000), 0)
        self.assertEqual([c.kwargs["target"] for c in rt.action.call_args_list], [[741, 452]]*2)

    def test_limit_consecutive_losses(self):
        lost = settlement(False)
        rt = runtime([lost]*4 + [board(0)]*2 + draw(0, lost) + [lost]*2, [30000]*4)
        with patch("daily.paint_coins.MAX_LOSSES", 2):
            self.assertFalse(PaintCoins(rt, {}).run())
        self.assertIn("连续多局", rt.log.call_args.args[0])

    def test_missing_retry_or_changed_balance_stops(self):
        lost = settlement(False, retry=False)
        rt = runtime([lost]*4, [30000]*2)
        self.assertFalse(PaintCoins(rt, {}).run())
        rt.action.assert_not_called()
        for won in (True, False):
            im = settlement(won)
            rt = runtime([im]*2, [29000]*2)
            with self.assertRaisesRegex(NavigationError, "预算变化异常"):
                PaintCoins(rt, {}).settlement(result(im[:, :, 0]), 30000)
            rt.action.assert_not_called()

    def test_partial_game_and_stale_capture_do_not_click(self):
        for n in (0, 1, 3):
            rt = runtime([board(n)]*4)
            rt.image_current.return_value = n != 0
            self.assertFalse(PaintCoins(rt, {}).run())
            rt.action.assert_not_called()

    def test_missing_highlight_never_clicks(self):
        clock = [0.]
        rt = runtime([board(0)]*70)

        def advance(seconds):
            clock[0] += seconds
            return True

        rt.pause.side_effect = advance
        with patch("daily.paint_coins.time.monotonic", side_effect=lambda: clock[0]):
            self.assertFalse(PaintCoins(rt, {}).run())
        self.assertEqual([c.args for c in rt.action.call_args_list], [("TouchMove",)]*3)

    def test_stop_during_aim(self):
        rt = runtime([board(0)]*4 + [TaskStopped("stopped")])
        with self.assertRaises(TaskStopped):
            PaintCoins(rt, {}).run()
        self.assertEqual([c.args for c in rt.action.call_args_list], [("TouchMove",)])

    def test_weekly_skip(self):
        rt = runtime([frame()]*2)
        with patch("daily.paint_coins.AccountState.for_runtime") as account:
            account.return_value.load.return_value = {"observations": {"paint_completed": period_key("paint_coins")}}
            self.assertTrue(PaintCoins(rt, {}).run())
            rt.key.assert_not_called()
            rt.action.assert_not_called()

    def test_weekly_reset_at_monday_4am_china_time(self):
        before = datetime(2026, 12, 13, 19, 59, tzinfo=timezone.utc)
        after = before.replace(hour=20, minute=0)
        self.assertEqual(period_key("paint_coins", before), "2026-12-07")
        self.assertEqual(period_key("paint_coins", after), "2026-12-14")

    def test_completion_only_for_empty_budget_in_same_week(self):
        for balance, end_week in ((0, "same"), (1500, "same"), (0, "next")):
            rt = runtime([frame()]*2)
            rt.hit.return_value = True
            game = PaintCoins(rt, {})
            data = {"observations": {}}
            with patch("daily.paint_coins.AccountState.for_runtime") as account, \
                    patch("daily.paint_coins.period_key", side_effect=["same", end_week]), \
                    patch.object(game, "enter", return_value=0), patch.object(game, "play", return_value=balance):
                account.return_value.load.return_value = data
                account.return_value.update.side_effect = lambda change: change(data)
                self.assertTrue(game.run())
            expected = {"paint_completed": "same"} if not balance and end_week == "same" else {}
            self.assertEqual(data["observations"], expected)


if __name__ == "__main__":
    unittest.main()
