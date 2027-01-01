"""Offline checks for the approach, stage selection and VIII trial."""
import json
import math
import re
from itertools import chain
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from daily import beast_parade as game
from daily import beast_map
from navigation.models import NavigationError, Point
from navigation.vision import Pose


def board():
    frame = np.zeros((720, 1280, 3), np.uint8)
    with np.load(game.REFERENCE) as data:
        for (x, y), patch in zip(game.POINTS, data["patches"], strict=True):
            frame[y-22:y+22, x-22:x+22] = patch[:, :, None]
        frame[92:111, 99:121] = data["count"][:, :, None]
    return frame


def runtime():
    rt = Mock(stopped=False, _focus_generation=1)
    rt.recognize.return_value = None
    rt.controller.resolution = (1600, 900)
    rt.ui.click_box.return_value = True
    rt.capture.return_value = board()
    rt.main.return_value = False
    rt.action.return_value = rt.pause.return_value = True
    return rt


def clicks(rt):
    return [call.kwargs["target"] for call in rt.action.call_args_list if call.args[0] == "Click"]


def ocr(*rows):
    return Mock(hit=True, filtered_results=[Mock(text=text, box=box) for text, box in rows])


def tiles(origins, *missing):
    frame = np.zeros((720, 1280, 3), np.uint8)
    with np.load(game.MENU_REFERENCE) as ref:
        for name, (x, y) in origins.items():
            if name not in missing:
                tile = ref[name]
                h, w = tile.shape
                frame[y:y+h, x:x+w] = tile[:, :, None]
    return frame


def menu(*missing):
    return tiles(game.MENU_ORIGINS, *missing)


def replay(done=0):
    frame = board()
    if done:
        frame += tiles({"board_label": game.ORIGINS["board_label"]})
        for x, y in game.POINTS[:done]:
            frame[y-15:y+16, x-15:x+16] = (82, 188, 149)
    yield frame
    yield frame
    for remaining in range(len(game.POINTS) - done - 1, 0, -1):
        frame = np.zeros_like(frame)
        cv2.putText(frame, str(remaining), (100, 107), cv2.FONT_HERSHEY_SIMPLEX, .48, (255,)*3, 1)
        yield frame
        yield frame
    yield from settlement()


def settlement():
    result = tiles({**game.RESULT_ORIGINS, "behind_reward": game.ORIGINS["behind_reward"]})
    yield result
    yield result
    yield tiles(game.EXIT_ORIGINS)
    yield menu()


class BeastMapTest(unittest.TestCase):
    def setUp(self):
        self.rt = runtime()
        self.rt.hit.return_value = True
        self.rt.text.return_value = ""
        self.frame = np.full((720, 1280, 3), 145, np.uint8)
        self.frame[218:320, 711:722] = 110
        self.rt.capture.return_value = self.frame
        self.tp = beast_map.BeastTeleporter(self.rt, Mock())
        self.tp.center = Mock(return_value=[640, 360])
        self.tp.check = Mock()
        self.checkpoint = {"x": 4069.368, "y": 9156.471}

    def test_any_single_marker_suffices_without_clicking(self):
        with np.load(beast_map.REFERENCE) as refs:
            for key, dx in (("game", 40), ("beast", 69), ("tree", 113)):
                with self.subTest(key=key):
                    frame = self.frame.copy()
                    patch = refs[key]
                    h, w = patch.shape
                    x = 640 + dx - w//2
                    frame[250:250+h, x:x+w] = patch[:, :, None]
                    self.rt.capture.return_value = frame
                    self.tp._inspect(self.checkpoint)
                    self.rt.action.assert_not_called()
                    self.rt.main.assert_not_called()

    def test_unrelated_game_elsewhere_and_no_local_markers(self):
        with np.load(beast_map.REFERENCE) as refs:
            patch = refs["game"]
            h, w = patch.shape
            self.frame[250:250+h, 330:330+w] = patch[:, :, None]
        with self.assertRaisesRegex(NavigationError, "请先完成前置任务「巨兽养成」"):
            self.tp._inspect(self.checkpoint)
        self.rt.action.assert_called_once_with("Click", target=[683, 265], focus_generation=1)
        self.assertEqual(self.rt.capture.call_count, 8)
        self.rt.main.assert_called_once()

    def test_overlapping_markers_confirmed_by_popup(self):
        self.tp.region, self.tp.zoom = Mock(), Mock()
        self.rt.main.return_value = True
        self.rt.text.side_effect = ["", "萌兽排排走"]
        self.tp._inspect(self.checkpoint)
        self.assertEqual(self.rt.text.call_args.args[1], "萌兽排排走|小巨兽")
        self.rt.ui.open_map.assert_called_once()
        self.tp.region.assert_called_once_with(self.checkpoint)
        self.tp.zoom.assert_called_once()

    def test_map_list_on_other_side_uses_one_full_scan(self):
        self.tp.region, self.tp.zoom = Mock(), Mock()
        self.rt.main.return_value = True
        self.rt.recognize.return_value = ocr(("小巨兽", [310, 230, 65, 25]))
        self.tp._inspect(self.checkpoint)
        self.rt.recognize.assert_called_once()
        self.rt.ui.open_map.assert_called_once()

    def test_unverified_map_never_reports_missing_quest(self):
        for invalid in (None, np.zeros_like(self.frame), self.frame[:300]):
            with self.subTest(shape=getattr(invalid, "shape", None)):
                self.rt.capture.return_value = invalid
                with self.assertRaisesRegex(NavigationError, "无法判断"):
                    self.tp._inspect(self.checkpoint)
                self.rt.action.assert_not_called()
        self.tp.center.side_effect = NavigationError("定位失败")
        with self.assertRaisesRegex(NavigationError, "定位失败"):
            self.tp._inspect(self.checkpoint)
        self.rt.action.assert_not_called()

    def test_near_spire_still_checks_quest_before_walking(self):
        self.tp.nearby = Mock(return_value=Pose(4069, 9156, .9, .1, 0, 1))
        self.tp.transport = Mock(side_effect=lambda cp, on_map_ready: on_map_ready())
        route = Mock(document={"teleport": self.checkpoint}, start_radius=6, points=[Mock(x=4069, y=9155)])
        with self.assertRaisesRegex(NavigationError, "请先完成.*前置任务"):
            self.tp.prepare(route)
        self.rt.hold.assert_not_called()
        self.rt.key.assert_not_called()

    def test_only_skip_teleport_inside_polyline_radius_after_quest_check(self):
        self.rt.recognize.return_value = Mock(hit=True)
        self.tp.transport = Mock()
        self.tp._inspect = Mock()
        self.rt.main.return_value = True
        route = Mock(document={"teleport": self.checkpoint}, start_radius=6,
                     points=[Point(4069, 9155), Point(4069, 9095)])
        for distance in (1, 10):
            pose = Pose(4069+distance, 9125, .9, .1, 0, 1)
            self.tp.locator.locate.return_value = pose
            self.assertEqual(self.tp.prepare(route), pose if distance <= 6 else None)
            self.assertEqual(self.tp.transport.call_args.kwargs["on_map_ready"](), distance > 6)
        self.assertEqual(self.tp._inspect.call_count, 2)
        self.rt.main.assert_called_once()

    def test_spire_requires_two_consistent_terrain_matches(self):
        rng = np.random.default_rng(23)
        terrain = rng.integers(0, 255, (400, 720), dtype=np.uint8)
        frame = cv2.cvtColor(cv2.resize(terrain[20:380, 40:680], (1280, 720),
                                       interpolation=cv2.INTER_NEAREST), cv2.COLOR_GRAY2BGR)
        self.assertEqual(beast_map.local_spire(frame, terrain, 360, 200, .5), [640, 360])
        frame[424:560, 370:560] = 0
        self.assertIsNone(beast_map.local_spire(frame, terrain, 360, 200, .5))


class BeastParadeTest(unittest.TestCase):
    def test_one_screen_scan_can_start_from_displaced_text(self):
        rt = runtime()
        rt.capture.return_value = np.zeros_like(board())
        start = [892, 496, 112, 35]
        rt.recognize.return_value = ocr(
            ("萌兽排排走", [120, 140, 120, 27]), ("普通模式", [385, 152, 60, 25]),
            ("Ⅷ", [198, 449, 34, 32]), ("萌兽排排走 · Ⅷ", [725, 161, 350, 50]),
            ("开启 挑战", start))
        rt.ui.click_box.return_value = False
        self.assertFalse(game.run(rt, navigate=True))
        rt.ui.click_box.assert_called_once_with(start, focus_generation=1)
        rt.recognize.assert_called_once()
        self.assertEqual(rt.recognize.call_args.args[1]["roi"], [0, 0, 1280, 720])
        rt.main.assert_not_called()

    def test_unrelated_challenge_or_wrong_title_never_starts(self):
        rt = runtime()
        rt.recognize.return_value = ocr(("开启挑战", [1001, 530, 85, 28]))
        self.assertIsNone(game._Page(rt, np.zeros_like(board())).start_button())
        rt.recognize.return_value = ocr(("萌兽排排走 · Ⅶ", [725, 161, 350, 50]))
        self.assertIsNone(game._Page(rt, menu()).start_button())

    def test_new_frame_cannot_reuse_old_exit_or_click_after_focus_change(self):
        rt = runtime()
        blank = np.zeros_like(board())
        result = ocr(("挑战成功", [523, 301, 230, 52]), ("回溯次数0", [593, 380, 100, 25]),
                     ("退出", [500, 525, 68, 26]))
        rt.recognize.side_effect = [result, None]
        self.assertEqual(game._Page(rt, blank).exit_button(), [500, 525, 68, 26])
        self.assertIsNone(game._Page(rt, blank.copy()).exit_button())
        rt.recognize.side_effect = lambda *a, **kw: (setattr(rt, "_focus_generation", 2), result)[1]
        self.assertFalse(game.run(rt, navigate=True))
        rt.ui.click_box.assert_not_called()
        rt.main.assert_not_called()

    def test_full_scan_finds_off_center_prompt_only_in_world(self):
        rt = runtime()
        rt.text.return_value = ""
        rt.recognize.return_value = ocr(("F 开启挑战", [930, 457, 100, 30]))
        rt.hit.return_value = False
        self.assertFalse(game._challenge_prompt(rt))
        rt.recognize.assert_not_called()
        rt.hit.return_value = True
        self.assertTrue(game._challenge_prompt(rt))
        rt.recognize.assert_called_once()

    def test_no_full_screen_ocr_in_51_click_loop(self):
        rt = runtime()
        rt.capture.side_effect = chain([menu()], replay())
        checkpoints = []
        rt.recognize.side_effect = lambda *a, **kw: checkpoints.append(len(clicks(rt)))
        with patch.object(game, "aim_rabbit", side_effect=lambda rt, x, y, focus: [x, y]):
            self.assertTrue(game.run(rt))
        self.assertEqual(len(clicks(rt)), 51)
        self.assertEqual(checkpoints, [0, 0, 51, 51, 51])

    def test_reward_only_uses_amount_beside_bling(self):
        rt = runtime()
        frame = np.zeros_like(board())
        rt.recognize.return_value = ocr(("1950", [900, 80, 38, 20]), ("1,950", [645, 385, 36, 17]))
        page = game._Page(rt, frame)
        self.assertEqual(game._reward_amount(rt, page, [607, 324, 64, 60]), 1950)
        rt.recognize.assert_called_once()
        rt.recognize.return_value = None
        self.assertIsNone(game._reward_amount(rt, page, [570, 262, 64, 60]))

    def test_builtin_route_ends_facing_the_table_without_collect(self):
        path = game.REFERENCE.parents[1] / "routes/daily/beast_parade.json"
        route = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(route["teleport"]["name"], "安眠之林")
        self.assertEqual(route["start_radius"], 6)
        self.assertEqual([(p["x"], p["y"]) for p in route["points"]], [
            (4069.93, 9155.17), (4049.28, 9119.33), (4040.38, 9087.62),
            (4066.44, 9101.05), (4080.82, 9103.77), (4094.47, 9103.65),
            (4089.85, 9111.03), (4089.85, 9111.03)])
        self.assertEqual([p["radius"] for p in route["points"][:-1]], [1, 1, .6, .6, .6, 1, .6])
        self.assertEqual([p.get("action") for p in route["points"] if p.get("action")], ["face"])
        self.assertEqual(route["points"][-1]["params"], {"facing_heading": 217.94, "required": True})

    @patch.object(game, "_navigate", return_value=True)
    def test_ring_before_one_interaction(self, navigate):
        rt = runtime()
        rt.text.side_effect = ["", "开启挑战"]
        rt.key.return_value = True
        self.assertTrue(game._open_challenge(rt))
        navigate.assert_called_once_with(rt)
        commands = [c for c in rt.method_calls if c[0] in ("hold", "key")]
        self.assertEqual(commands, [("hold", ("forward", .25), {}),
                                    ("hold", ("bell", 2.0), {}), ("key", ("interact",), {})])

    def test_challenge_prompt_on_either_side_of_player(self):
        # The 1920x1080 failure frame has the prompt left of centre after scaling.
        rt = runtime()
        rt.hit.return_value = True
        rt.text.return_value = "开启挑战"
        self.assertTrue(game._challenge_prompt(rt))
        rt.hit.assert_called_once_with("MaaNikki_MainDetected", image=rt.capture.return_value)
        roi, expected = rt.text.call_args.args
        self.assertEqual(expected, "开启挑战")
        left, top, width, height = roi
        for x, y in ((564, 325), (745, 279), (420, 392)):
            with self.subTest(x=x, y=y):
                self.assertTrue(left <= x and x + 85 <= left + width)
                self.assertTrue(top <= y and y + 22 <= top + height)

    @patch.object(game, "_navigate", return_value=True)
    def test_never_interact_after_failed_approach_bell_or_missing_prompt(self, navigate):
        for reason in ("route", "step", "bell", "missing", "stopped", "focus"):
            with self.subTest(reason=reason):
                rt = runtime()
                navigate.return_value = reason != "route"
                rt.hold.side_effect = [reason != "step", reason != "bell"]
                rt.text.return_value = "" if reason == "missing" else "开启挑战"
                if reason == "stopped":
                    rt.stopped = True
                if reason == "focus":
                    rt.capture.side_effect = lambda: (setattr(rt, "_focus_generation", 2), board())[1]
                self.assertFalse(game._open_challenge(rt))
                rt.key.assert_not_called()
                if reason in ("route", "stopped"):
                    rt.hold.assert_not_called()
                if reason == "step":
                    rt.hold.assert_called_once_with("forward", .25)

    @patch.object(game, "_navigate", return_value=False)
    def test_recover_world_before_navigation(self, navigate):
        for page in ("MaaNikki_MenuReady", "MaaNikki_MainDetected", "other"):
            for recovered in (True, False):
                with self.subTest(page=page, recovered=recovered):
                    navigate.reset_mock()
                    rt = runtime()
                    rt.capture.return_value = np.zeros_like(board())
                    rt.hit.side_effect = lambda node, image: node == page
                    rt.main.return_value = recovered
                    self.assertFalse(game.run(rt, navigate=True))
                    rt.hit.assert_called_once_with("MaaNikki_MenuReady", image=rt.capture.return_value)
                    rt.main.assert_called_once_with()
                    self.assertEqual(navigate.call_count, int(recovered))
                    rt.hold.assert_not_called()
                    rt.key.assert_not_called()

    def test_no_world_recovery_on_stage_menu_or_board(self):
        for frame in (menu("normal"), menu("last"), board()):
            rt = runtime()
            rt.capture.return_value = frame
            rt.action.return_value = False
            self.assertFalse(game.run(rt, navigate=True))
            rt.main.assert_not_called()
            rt.hold.assert_not_called()
        rt = runtime()
        rt.capture.return_value = np.zeros_like(board())
        self.assertFalse(game.run(rt, navigate=False))
        rt.main.assert_not_called()

    @patch.object(game, "_navigate", return_value=True)
    def test_scroll_then_verify_selected_title_before_start(self, navigate):
        rt = runtime()
        world = np.zeros_like(board())
        rt.hit.side_effect = lambda node, image: node == "MaaNikki_MainDetected"
        rt.main.return_value = True
        rt.text.return_value = "开启挑战"
        top = menu("last", "selected")
        rt.capture.side_effect = chain([world, world, top, top, menu("selected"), menu()], replay())
        rt.capture_parked.return_value = np.full_like(world, 0)
        with patch.object(game, "aim_rabbit", side_effect=lambda rt, x, y, focus: [x, y]):
            self.assertTrue(game.run(rt, navigate=True))
        navigate.assert_called_once_with(rt)
        calls = [c[0] for c in rt.method_calls if c[0] in ("hold", "key", "ui.scroll", "ui.click_box")]
        self.assertEqual(calls, ["hold", "hold", "key", "ui.scroll", "ui.scroll"] + ["ui.click_box"] * 4)
        self.assertTrue(all(c.args[1] < 0 for c in rt.ui.scroll.call_args_list))
        self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list],
                         [[49, 574, 40, 29], [1089, 634, 106, 29], [820, 620], [609, 455, 62, 36]])
        rt.ui.wait_page.assert_not_called()
        rt.main.assert_called_once_with()
        self.assertEqual(len(clicks(rt)), 51)

    def test_both_modes_start_and_finish_one_round_from_menu(self):
        for navigate in (False, True):
            for selected in (False, True):
                with self.subTest(navigate=navigate, selected=selected):
                    rt = runtime()
                    rt.controller.resolution = (1920, 1080)
                    frames = [menu()] if selected else [menu("selected", "last"), menu("selected"), menu()]
                    rt.capture.side_effect = chain(frames, replay())
                    with patch.object(game, "aim_rabbit", side_effect=lambda rt, x, y, focus: [x, y]):
                        self.assertTrue(game.run(rt, navigate=navigate))
                    expected = [] if selected else [[49, 574, 40, 29]]
                    expected += [[1089, 634, 106, 29], [820, 620], [609, 455, 62, 36]]
                    self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list], expected)
                    self.assertEqual(rt.ui.scroll.call_count, int(not selected))
                    self.assertEqual(len(clicks(rt)), 51)
                    rt.main.assert_not_called()
                    rt.hold.assert_not_called()
                    rt.key.assert_not_called()

    def test_round_options_use_full_reward_and_keep_custom_count_separate(self):
        root = Path(__file__).resolve().parents[1]
        task = json.loads((root / "tasks/BeastParade.json").read_bytes())
        node = task["task"][0]["entry"]
        target = task["option"]["BeastParadeTarget"]
        full, medium, custom = target["cases"]
        self.assertEqual(target["default_case"], full["name"])
        self.assertIn("巨兽养成", task["task"][0]["description"])
        self.assertIn("丝线已刷满", medium["label"])
        pipeline = json.loads((root / "resource/pipeline/route_studio.json").read_bytes())
        defaults = pipeline[node]["custom_action_param"]
        self.assertEqual(defaults["rounds"], math.ceil(160000 / game.FULL_BLING))
        self.assertEqual(defaults["duration_seconds"], game.DEFAULT_DURATION)
        for case, goal in ((full, 160000), (medium, 120000)):
            limit = case["pipeline_override"][node]["custom_action_param"]["rounds"]
            self.assertEqual(limit, math.ceil(goal / game.FULL_BLING))
            rt = runtime()
            def verified(rt, replay, *, navigate, single):
                self.assertTrue(navigate)
                self.assertFalse(single)
                replay.points = game.POINTS
                return 1950
            with patch.object(game, "_first_round", side_effect=verified) as first, \
                    patch.object(game, "_timed_round", return_value=1950) as play:
                self.assertTrue(game.run(rt, navigate=True, rounds=limit))
            first.assert_called_once()
            self.assertEqual(play.call_count, limit - 1)
            self.assertIn(str(limit * game.FULL_BLING), rt.log.call_args.args[0])
        nested = task["option"][custom["option"][0]]
        field = nested["inputs"][0]
        self.assertEqual(field["pipeline_type"], "int")
        self.assertEqual(nested["pipeline_override"][node]["custom_action_param"]["rounds"], "{rounds}")
        self.assertTrue(re.fullmatch(field["verify"], field["default"]))
        for value in ("0", "-1", "", "1.5", "abc", True, 1.5, None):
            self.assertFalse(re.fullmatch(field["verify"], str(value)))
            rt = runtime()
            self.assertFalse(game.run(rt, rounds=value))
            rt.capture.assert_not_called()

    def test_duration_input_keeps_fractional_seconds(self):
        root = Path(__file__).resolve().parents[1]
        task = json.loads((root / "tasks/BeastParade.json").read_bytes())
        node = task["task"][0]["entry"]
        self.assertIn("BeastParadeDuration", task["task"][0]["option"])
        option = task["option"]["BeastParadeDuration"]
        field, = option["inputs"]
        self.assertEqual(float(field["default"]), game.DEFAULT_DURATION)
        self.assertEqual(field["pipeline_type"], "string")
        self.assertEqual(option["pipeline_override"][node]["custom_action_param"]["duration_seconds"],
                         "{duration_seconds}")
        for value in ("28", "51", "30.6"):
            self.assertTrue(re.fullmatch(field["verify"], value))
        for value in ("0", "0.0", "-1", "", "NaN", "inf", "abc", True, None):
            self.assertFalse(re.fullmatch(field["verify"], str(value)))
            rt = runtime()
            self.assertFalse(game.run(rt, duration_seconds=value))
            rt.capture.assert_not_called()

    def test_first_click_delay_input_defaults_to_auto_and_accepts_fractional_seconds(self):
        root = Path(__file__).resolve().parents[1]
        task = json.loads((root / "tasks/BeastParade.json").read_bytes())
        node = task["task"][0]["entry"]
        self.assertIn("BeastParadeFirstClickDelay", task["task"][0]["option"])
        option = task["option"]["BeastParadeFirstClickDelay"]
        field, = option["inputs"]
        self.assertEqual(field["default"], "0")
        self.assertEqual(field["pipeline_type"], "string")
        self.assertEqual(option["pipeline_override"][node]["custom_action_param"]["first_click_delay"],
                         "{first_click_delay}")
        for value in ("0", "0.5", "2.36", "5"):
            self.assertTrue(re.fullmatch(field["verify"], value))
        for value in ("-1", "", "NaN", "inf", "abc", True, None):
            self.assertFalse(re.fullmatch(field["verify"], str(value)))
            rt = runtime()
            self.assertFalse(game.run(rt, first_click_delay=value))
            rt.capture.assert_not_called()

    def test_manual_delay_is_measured_from_release_without_extra_loading_or_slot(self):
        for delay, duration in ((2.36, 28.05), (4.5, 25.5), (.4, 51)):
            rt = runtime()
            rt.capture.side_effect = [menu()]
            plan = game._Replay(load_seconds=7, points=game.POINTS)
            now = 0
            times = []

            def wait(seconds):
                nonlocal now
                now += seconds
                return True

            def action(name, **kwargs):
                if name == "Click":
                    times.append(now)
                    return wait(.05)
                return wait(.025)

            rt.action.side_effect = action
            rt.pause.side_effect = wait
            with patch.object(game, "_settlement", return_value=1950), \
                    patch.object(game.time, "monotonic", side_effect=lambda: now):
                self.assertEqual(game._timed_round(rt, plan, duration, delay), 1950)
            self.assertEqual(clicks(rt)[0], [1142, 648])
            self.assertEqual(clicks(rt)[1:], [list(point) for point in game.POINTS])
            release = times[0] + .05
            for i, t in enumerate(times[1:]):
                self.assertAlmostEqual(t - release, delay + duration * i / 51)
            self.assertEqual([c.args[0] for c in rt.action.call_args_list[-51:]], ["Click"] * 51)
            rt.capture.assert_called_once()

    def test_first_click_delay_applies_only_after_full_verified_round(self):
        rt = runtime()
        rt.capture.side_effect = chain([menu()], replay())
        with patch.object(game, "aim_rabbit", side_effect=lambda rt, x, y, focus: [x, y]), \
                patch.object(game, "_timed_round", return_value=1950) as timed:
            self.assertTrue(game.run(rt, rounds=2, first_click_delay="2.36"))
        timed.assert_called_once()
        self.assertEqual(timed.call_args.args[3], 2.36)
        self.assertEqual(len(clicks(rt)), 51)

    def test_timed_clicks_use_uniform_intervals_without_hover_or_board_checks(self):
        for duration in (24, 28, 28.05, 30, 51):
            rt = runtime()
            plan = game._Replay(points=game.POINTS)
            now = 0
            times = []

            def wait(seconds):
                nonlocal now
                now += seconds
                return True

            def action(name, **kwargs):
                self.assertEqual(name, "Click")
                self.assertIs(kwargs["ui_click"], False)
                self.assertEqual(kwargs["focus_generation"], rt._focus_generation)
                times.append(now - plan.load_seconds)
                return wait(.05)

            rt.action.side_effect = action
            rt.pause.side_effect = wait
            with patch.object(game, "_start_challenge", return_value=True), \
                    patch.object(game, "_settlement", return_value=1950), \
                    patch.object(game.time, "monotonic", side_effect=lambda: now):
                self.assertEqual(game._timed_round(rt, plan, duration), 1950)
            self.assertEqual(clicks(rt), [list(p) for p in game.POINTS])
            self.assertEqual(len(times), 51)
            self.assertAlmostEqual(times[0], .5 + duration / 51)
            for before, after in zip(times, times[1:]):
                self.assertAlmostEqual(after - before, duration / 51)
            rt.capture.assert_not_called()
            rt.capture_parked.assert_not_called()
            rt.recognize.assert_not_called()

    def test_focus_change_during_third_click_wait_stops_before_crossing_board(self):
        rt = runtime()
        def wait(seconds):
            if len(clicks(rt)) == 2:
                rt._focus_generation += 1
            return True

        rt.pause.side_effect = wait
        with patch.object(game, "_start_challenge", return_value=True):
            self.assertIsNone(game._timed_round(rt, game._Replay(points=game.POINTS), 25.5))
        self.assertEqual(clicks(rt), [list(p) for p in game.POINTS[:2]])
        self.assertEqual(rt.action.call_count, 2)
        rt.capture.assert_not_called()

    def test_stop_or_focus_change_during_timed_wait_cancels_click(self):
        for attr, value in (("stopped", True), ("_focus_generation", 2)):
            rt = runtime()
            def interrupt(seconds):
                setattr(rt, attr, value)
                return True
            rt.pause.side_effect = interrupt
            with patch.object(game, "_start_challenge", return_value=True):
                self.assertIsNone(game._timed_round(rt, game._Replay(points=game.POINTS), 51))
            rt.action.assert_not_called()
            rt.capture.assert_not_called()

    def test_two_complete_boards_restart_from_menu_without_world_travel(self):
        rt = runtime()
        rt.capture.side_effect = chain([menu()], replay(), [menu()], settlement())
        with patch.object(game, "aim_rabbit", side_effect=lambda rt, x, y, focus: [x+2, y-14]) as rabbit, \
                patch.object(game, "_timed_round", wraps=game._timed_round) as timed:
            self.assertTrue(game.run(rt, navigate=True, rounds="2", duration_seconds="51"))
        self.assertEqual(timed.call_args.args[2], 51)
        self.assertEqual(rabbit.call_count, 2)
        self.assertEqual(len(clicks(rt)), 102)
        self.assertEqual(clicks(rt)[:51], clicks(rt)[51:])
        self.assertEqual(clicks(rt)[51+19], [592, 500])
        self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list],
                         [[1089, 634, 106, 29], [820, 620], [609, 455, 62, 36]] * 2)
        self.assertIn("2/2 局，共获得 3900", rt.log.call_args.args[0])
        rt.main.assert_not_called()
        rt.ui.scroll.assert_not_called()

    def test_partial_reward_stops_after_second_round_and_counts_actual_amount(self):
        rt = runtime()
        rt.capture.side_effect = chain([menu()], replay(), [menu()], settlement())
        with patch.object(game, "aim_rabbit", side_effect=lambda rt, x, y, focus: [x, y]), \
                patch.object(game, "_reward_amount", side_effect=[1950, 1950, 500, 500]):
            self.assertTrue(game.run(rt, rounds=83))
        self.assertEqual(len(clicks(rt)), 102)
        self.assertIn("2/83 局，共获得 2450", rt.log.call_args.args[0])
        rt.main.assert_not_called()

    def test_resume_requires_one_complete_verified_round_before_timing(self):
        for initial, remaining in ((settlement(), 0), (replay(done=28), 23)):
            with self.subTest(remaining=remaining):
                rt = runtime()
                rt.capture.side_effect = chain(initial, [menu()], replay(), [menu()], settlement())
                with patch.object(game, "aim_rabbit", side_effect=lambda rt, x, y, focus: [x, y]), \
                        patch.object(game, "_timed_round", wraps=game._timed_round) as timed:
                    self.assertTrue(game.run(rt, rounds=3))
                self.assertEqual(len(clicks(rt)), remaining + 102)
                timed.assert_called_once()
                self.assertEqual(timed.call_args.args[2], 28)

    def test_success_without_bling_stops_before_next_board(self):
        rt = runtime()
        rt.capture.side_effect = [tiles(game.EXIT_ORIGINS)] * 17 + [menu()]
        self.assertTrue(game.run(rt, navigate=True, rounds=62))
        self.assertIn("今日噗灵已满", str(rt.log.call_args_list))
        self.assertIn("1/62 局，共获得 0", rt.log.call_args.args[0])
        rt.ui.click_box.assert_called_once_with([609, 455, 62, 36], focus_generation=1)
        rt.main.assert_not_called()

    def test_stop_or_failed_settlement_never_restarts(self):
        for stopped in (False, True):
            rt = runtime()
            def first(*args, **kwargs):
                rt.stopped = stopped
                return 1950 if stopped else None
            with patch.object(game, "_first_round", side_effect=first), patch.object(game, "_enter_board") as enter:
                self.assertFalse(game.run(rt, navigate=True, rounds=83))
            enter.assert_not_called()

    def test_menu_must_match_each_target(self):
        for missing, count in (("menu", 0), ("last", 0), ("selected", 1), ("start", 1)):
            with self.subTest(missing=missing):
                rt = runtime()
                rt.hit.return_value = False
                rt.capture.return_value = menu(missing)
                self.assertFalse(game.run(rt, navigate=True))
                self.assertEqual(rt.ui.click_box.call_count, count)
                rt.action.assert_not_called()
                rt.hold.assert_not_called()
                rt.key.assert_not_called()

    def test_shift_and_missing_count(self):
        frame = board()
        self.assertEqual(game.calibrate(np.roll(frame, (2, -3), axis=(0, 1))), (-3, 2))
        frame[:115] = 0
        self.assertIsNone(game.calibrate(frame))

    def test_wrong_layout(self):
        rt = runtime()
        rt.capture.return_value[145:] = 0
        self.assertFalse(game.run(rt))
        rt.action.assert_not_called()

    def test_sheep_below_and_cursor_only(self):
        rt = runtime()
        rt.capture.side_effect = replay()
        frame = board()
        x, y = game.POINTS[19]
        frame[y+1:y+4, x-33:x+33] = 255
        frame[y-14:y+5, x:x+10] = 255
        rt.capture_parked.return_value = frame
        self.assertFalse(game.run(rt))
        self.assertEqual(len(clicks(rt)), 19)
        self.assertEqual(rt.capture_parked.call_count, 4)

    def test_retry_then_finish(self):
        rt = runtime()
        rt.controller.resolution = (2560, 1440)
        rt.capture.side_effect = replay()
        frame = board()
        for step in game.RABBITS:
            x, y = game.POINTS[step-1]
            for dx in (-18, 18):
                frame[y-24:y-8, x+dx:x+dx+2] = 255
        rt.capture_parked.side_effect = [board(), frame, frame]
        self.assertTrue(game.run(rt))
        expected = [list(point) for point in game.POINTS]
        expected[19] = [592, 500]
        expected[44] = [554, 182]
        self.assertEqual(clicks(rt), expected)
        self.assertEqual(len(expected), 51)

    def test_stop_before_second_click(self):
        rt = runtime()
        rt.pause.side_effect = [True, False]
        self.assertFalse(game.run(rt))
        self.assertEqual(len(clicks(rt)), 1)

    def test_unsupported_raw_size_before_any_input(self):
        rt = runtime()
        rt.controller.resolution = (1920, 1200)
        self.assertFalse(game.run(rt, navigate=True))
        rt.main.assert_not_called()
        rt.action.assert_not_called()

    def test_narrow_rabbit_right_edge(self):
        frame = np.zeros_like(board())
        x, y = game.POINTS[44]
        frame[y-25:y-5, x-17:x-15] = 240
        frame[y-18:y, x+7:x+9] = 225
        self.assertTrue(game.rabbit_outline(frame, x, y))
        frame[y-18:y, x+7:x+9] = 0
        self.assertFalse(game.rabbit_outline(frame, x, y))

    def test_unchanged_counter_does_not_advance(self):
        rt = runtime()
        self.assertFalse(game.run(rt))
        self.assertEqual(len(clicks(rt)), 1)

    def test_cleared_cell_with_delayed_counter(self):
        rt = runtime()
        x, y = game.POINTS[0]
        frame = board()
        before = game._counter(frame)
        frame[y-10:y+11, x-10:x+11] = (82, 188, 149)
        rt.capture.return_value = frame
        self.assertIsNotNone(game._wait_progress(rt, before, 1, x, y))
        rt._focus_generation = 2
        self.assertIsNone(game._wait_progress(rt, before, 1, x, y))

    def test_flowers_and_interrupted_round(self):
        frame = board()
        frame += tiles({"board_label": game.ORIGINS["board_label"]})
        for x, y in game.POINTS[:28]:
            frame[y-15:y+16, x-15:x+16] = (82, 188, 149)
        x, y = game.POINTS[27]
        frame[y-8:y+8, x-8:x+8] = (215, 210, 220)
        self.assertTrue(game._empty_cell(frame, x, y))
        self.assertEqual(game._resume_step(frame), 29)
        x, y = game.POINTS[30]
        frame[y-15:y+16, x-15:x+16] = (82, 188, 149)
        self.assertIsNone(game._resume_step(frame))

    def test_delayed_full_reward_after_success(self):
        rt = runtime()
        rt.text.return_value = "挑战成功"
        rt.capture.side_effect = [board()] * 8 + [tiles(game.RESULT_ORIGINS)] * 5 + [tiles(game.EXIT_ORIGINS), menu()]
        self.assertEqual(game._settlement(rt, 1), 1950)
        self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list], [[820, 620], [609, 455, 62, 36]])
        self.assertIn("1950", str(rt.log.call_args_list))
        self.assertNotIn("已满", str(rt.log.call_args_list))

    def test_only_success_means_cap_but_timeout_and_failure_do_not(self):
        for message in ("挑战成功", "挑战失败", ""):
            with self.subTest(message=message):
                rt = runtime()
                rt.text.return_value = message
                if message == "挑战成功":
                    rt.capture.side_effect = [tiles(game.EXIT_ORIGINS)] * 17 + [menu()]
                self.assertEqual(game._settlement(rt, 1), 0 if message == "挑战成功" else None)
                self.assertEqual("已满" in str(rt.log.call_args_list), message == "挑战成功")
                if message == "挑战成功":
                    rt.ui.click_box.assert_called_once_with([609, 455, 62, 36], focus_generation=1)
                else:
                    rt.ui.click_box.assert_not_called()

    def test_partial_and_unreadable_rewards(self):
        for amount in ("1,949", "500", "0", "??"):
            with self.subTest(amount=amount):
                rt = runtime()
                n = 12 if amount == "??" else 2
                rt.capture.side_effect = [tiles(game.RESULT_ORIGINS, "full")] * n + [tiles(game.EXIT_ORIGINS), menu()]
                rt.recognize.return_value = Mock(hit=True, filtered_results=[Mock(text=amount)])
                expected = None if amount == "??" else int(amount.replace(",", ""))
                self.assertEqual(game._settlement(rt, 1), expected)
                self.assertEqual("今日噗灵已满" in str(rt.log.call_args_list), amount != "??")
                self.assertEqual(rt.ui.click_box.call_count, 2)

    def test_lost_reward_frame_breaks_consecutive_amount_confirmation(self):
        rt = runtime()
        reward = tiles(game.RESULT_ORIGINS)
        rt.capture.side_effect = [reward, None, reward, reward, reward, tiles(game.EXIT_ORIGINS), menu()]
        with patch.object(game, "_reward_amount", side_effect=[500, 500, 1950, 1950]):
            self.assertEqual(game._settlement(rt, 1), 1950)
        self.assertNotIn("已满", str(rt.log.call_args_list))

    def test_stalled_reward_does_not_get_an_extra_click(self):
        rt = runtime()
        rt.capture.return_value = tiles(game.RESULT_ORIGINS)
        self.assertIsNone(game._settlement(rt, 1))
        rt.ui.click_box.assert_called_once_with([820, 620], focus_generation=1)
        rt.ui.wait_page.assert_not_called()

    def test_no_exit_on_wrong_screen_or_focus_change(self):
        rt = runtime()
        rt.capture.return_value = tiles(game.EXIT_ORIGINS, "rewind")
        self.assertFalse(game.close_reward_and_exit(rt, 1))
        rt.ui.click_box.assert_called_once_with([820, 620], focus_generation=1)
        rt._focus_generation = 2
        self.assertFalse(game.exit_to_menu(rt, 1, [609, 455, 62, 36]))
        self.assertEqual(rt.ui.click_box.call_count, 1)

    def test_stuck_result_does_not_repeat_exit_or_infer_cap(self):
        rt = runtime()
        rt.capture.return_value = tiles(game.EXIT_ORIGINS)
        self.assertFalse(game.run(rt, navigate=True))
        rt.ui.click_box.assert_called_once_with([609, 455, 62, 36], focus_generation=1)
        self.assertNotIn("已满", str(rt.log.call_args_list))
        rt.main.assert_not_called()

    def test_resume_result_from_both_task_modes(self):
        for navigate in (False, True):
            for has_reward in (False, True):
                with self.subTest(navigate=navigate, has_reward=has_reward):
                    rt = runtime()
                    reward = tiles({**game.RESULT_ORIGINS, "behind_reward": game.ORIGINS["behind_reward"]})
                    frames = [reward] * 3 if has_reward else []
                    rt.capture.side_effect = frames + [tiles(game.EXIT_ORIGINS), None, menu("normal"), menu()]
                    self.assertTrue(game.run(rt, navigate=navigate))
                    expected = [[820, 620]] if has_reward else []
                    expected.append([609, 455, 62, 36])
                    self.assertEqual([c.args[0] for c in rt.ui.click_box.call_args_list], expected)
                    self.assertIn("已返回萌兽排排走选关页", rt.log.call_args.args[0])
                    rt.ui.wait_page.assert_not_called()
                    rt.key.assert_not_called()
                    rt.ui.scroll.assert_not_called()
                    rt.main.assert_not_called()
                    rt.hold.assert_not_called()
                    rt.action.assert_not_called()


if __name__ == "__main__":
    unittest.main()
