"""Offline tests for the Windows divination task. No device or account required."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import date
from itertools import count
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from daily.divination import (
    ENTRY, STREET, Divination, WALK, approach_key, detail, near, prompt, result_action,
)
from daily.divination_board import Board, CENTERS, GLYPHS, Move, PALETTE, SKILLS, digits, read_board, template
from navigation.models import NavigationError
from task_control import TaskStopped


def put(gray, name, x, y):
    ref = template(name)
    gray[y:y+ref.shape[0], x:x+ref.shape[1]] = ref


def settlement(count):
    g = np.zeros((720, 1280), np.uint8)
    put(g, "result", 807, 197)
    put(g, "revealed", 726, 312)
    put(g, "remaining", 811, 531)
    put(g, "exit", 785, 564)
    put(g, "again", 919, 564)
    if count is not None:
        g[533:553, 951:970] = np.split(template("counts"), 3)[count]
    return g


def deal():
    g = np.zeros((720, 1280), np.uint8)
    put(g, "title", 76, 21)
    put(g, "moves", 557, 49)
    put(g, "ten", 731, 53)
    put(g, "slash", 209, 346)
    for x, n in ((202, 0), (224, 4), (236, 0)):
        g[346:366, x-6:x+6] = digits(12, 20)[n]
    g[156:174, 1106:1117] = digits(11, 18)[0]
    image = cv2.cvtColor(g, cv2.COLOR_GRAY2BGR)
    refs = np.split(template("cards"), len(GLYPHS))
    for i, (x, y) in enumerate(CENTERS):
        image[y-36:y+36, x-36:x+36] = PALETTE[i % 5]
        image[y-28:y+28, x-28:x+28] = refs[i % 13][:, :, None]
    return image


def bgr(g):
    return cv2.cvtColor(g, cv2.COLOR_GRAY2BGR)


def panel():
    """The 露珀之家 detail on the big map: name bottom-left, 传送 bottom-right."""
    g = np.zeros((720, 1280), np.uint8)
    put(g, "destination", 120, 520)
    put(g, "teleport", 1050, 640)
    return bgr(g)


def spire_map():
    """The big map with the spire near the 真真占卜 pin and no detail open."""
    g = np.zeros((720, 1280), np.uint8)
    put(g, "map", 150, 520)
    put(g, "spire", 520, 430)
    return bgr(g)


def banner():
    """A skill's target selection: its banner replaces the board header."""
    g = cv2.cvtColor(deal(), cv2.COLOR_BGR2GRAY)
    g[40:95, 500:780] = 0
    put(g, "skill", 574, 58)
    return bgr(g)


def locator_at(**pose):
    """A street locator; nearby_pose reads the atlas's score floor from its spec."""
    locator = Mock()
    locator.spec = STREET
    if pose:
        locator.locate.return_value = Mock(**pose)
    return locator


def runtime(im):
    rt = Mock(stopped=False, _focus_generation=0)
    rt.observation_generation.return_value = 0
    rt.image_current.return_value = True
    rt.capture.return_value = im
    rt.input_guard.return_value = nullcontext(Mock())
    rt.finish.return_value = ("main", True)
    rt.pause.return_value = rt.action.return_value = True
    return rt


def screens(rt, before, after, swallowed):
    """The game ignores the first ``swallowed`` clicks, then shows ``after``."""
    clicks = []
    def action(name, **fields):
        if name == "Click":
            clicks.append(fields["target"])
        return True
    rt.action.side_effect = action
    rt.capture.side_effect = lambda: after if len(clicks) > swallowed else before
    return clicks


class DivinationTests(unittest.TestCase):
    def test_side_prompt_can_move_between_frames(self):
        frames = []
        for x, y in ((345, 381), (325, 428)):
            g = np.zeros((720, 1280), np.uint8)
            put(g, "talk", x-17, y-9)
            self.assertIsNotNone(prompt(g))
            frames.append(cv2.cvtColor(g, cv2.COLOR_GRAY2BGR))
        rt = runtime(frames[0])
        rt.capture.side_effect = frames
        locator = locator_at(x=180, y=110, score=.9, heading=None)
        Divination(rt).approach(locator)
        rt.key.assert_called_once_with("interact", .45)
        rt.hold.assert_not_called()
        rt.text.assert_not_called()

    def test_recover_from_street_then_confirm_ocr(self):
        pose = Mock(x=180, y=110, score=.9, heading=43)
        locator = locator_at()
        locator.locate.return_value = pose
        rt = runtime(np.zeros((720, 1280, 3), np.uint8))
        rt.text.side_effect = ["", "", "对话", "对话"]
        Divination(rt).approach(locator)
        rt.hold.assert_called_once_with("left", .18)
        rt.key.assert_called_once_with("interact", .45)
        pose.heading = 325
        self.assertEqual(approach_key(pose), "forward")
        pose.heading = None
        self.assertIsNone(approach_key(pose))

    def test_approach_never_blindly_interacts_or_walks_indefinitely(self):
        for main, reliable, heading, steps in ((False, True, 43, 0), (True, False, 43, 0),
                                                (True, True, None, 0), (True, True, 43, 3)):
            locator = locator_at(x=180, y=110, score=.9, heading=heading,
                                 position_reliable=reliable)
            rt = runtime(np.zeros((720, 1280, 3), np.uint8))
            rt.hit.return_value = main
            rt.text.return_value = ""
            with patch("daily.divination.time.monotonic", side_effect=range(20)):
                with self.assertRaises(NavigationError):
                    Divination(rt).approach(locator)
            self.assertEqual(rt.hold.call_count, steps)
            rt.key.assert_not_called()

    def test_arrow_cycle_and_no_wrap(self):
        icons = ["star"] * 36
        icons[4:7] = ["right", "right", "left"]
        b = Board(tuple(range(36)), tuple(icons), (), False, 10, 0, (0, 40))
        self.assertEqual(b.impact(4), {4, 5})
        self.assertEqual(b.impact(6), {6})
        icons[5] = "left"
        self.assertEqual(replace(b, icons=tuple(icons)).impact(4), {4, 5})

    def test_color_then_cross_then_arrow(self):
        colors = list(range(36))
        colors[9] = colors[16] = colors[15]
        icons = ["crystal"] * 36
        icons[9], icons[16] = "left", "cross"
        b = Board(tuple(colors), tuple(icons), (), False, 10, 0, (0, 40))
        self.assertEqual(b.impact(15), {4, 8, 9, 10, 12, 13, 14, 15, 16, 17, 22, 28, 34})

    def test_recorded_positions(self):
        # Eight recorded 6x6 boards, row-major. Tapping two cards in the
        # same group can give identical coverage, so compare the sets.
        glyphs = dict(zip("SLRDKFHBXUTVCGP", GLYPHS))
        cases = (
            ("00:46.1", "SLRDKKKFRKSKKDHBKXKKUKLKKTTFFKKKBTLF", "011231133343134401231033024444023103",
             10, 0, (0, 40), 10, 9, 9),
            ("02:14.1", "RFKKRDKKKFRUKKVKKFTBFKKKDUKFKRKXKKTH", "422434402041334420201320102220210411",
             10, 0, (0, 60), 15, 7, 7),
            ("02:53.1", "VKKFHHKDRFKKKKXRUKKKBFKLTBFFUKDUKKUT", "031223023011403111333404202304103344",
             3, 12, (51, 60), 4, 11, 11),
            ("03:10.1", "KKKKKHUFKLKLKHFKCBRKDRXFRKRFKKHDKKUS", "312104141340304331422021110304044212",
             10, 0, (0, 80), 16, 13, 13),
            ("03:14.1", "RRCKKHFVXLRHKKKKGLUFDRKFRKRFFKHDKKFS", "104443323424312110142041110344044202",
             9, 13, (15, 80), 10, 21, 21),
            ("03:22.1", "UBFRDKXGRKLRFVRULFUKBKKFRKKRFKHFLKFS", "431404311014421042122141100044042202",
             6, 30, (49, 80), 20, 7, 8),
            ("03:35.1", "FFTTFTTFGFTTTTPGGTFTTFFFTTTSTTTHTTTT", "214322032024305102202424212040130413",
             5, 43, None, 14, 7, 9),
            ("03:46.6", "FRLCDUTKTLRUTTRKCDFCCDCTTTCUGTTHKTGT", "200201003044334212222342212410133313",
             1, 43, None, 16, 32, 32),
        )
        for stamp, icons, colors, moves, insight, progress, tap, direct, largest in cases:
            with self.subTest(stamp=stamp):
                skills = tuple(SKILLS) if insight >= 15 else ("column", "row") if insight >= 10 else ()
                b = Board(tuple(map(int, colors)), tuple(glyphs[s] for s in icons), skills,
                          progress is None and "P" not in icons, moves, insight, progress)
                self.assertEqual(max(len(b.impact(i)) for i in range(36)), largest)
                self.assertEqual(len(b.impact(tap)), direct)
                move = b.choose()
                self.assertFalse(move.skill)
                self.assertEqual(move.cells, b.impact(tap))
                if stamp == "03:22.1":
                    self.assertEqual(b.rewards(move).footprints, 2)
                    # With only eight to go, take eight for sure over seven + footprints.
                    close = replace(b, progress=(72, 80), skills=(), insight=0)
                    self.assertEqual(len(close.choose().cells), 8)
                if stamp == "02:53.1":
                    close = replace(b, progress=(54, 60))
                    self.assertIn(close.choose().skill, ("column", "row"))

    def test_priority_on_lucky_card(self):
        icons = ["star"] * 36
        icons[25] = "ball"
        for skills in ((), ("column", "row", "square")):
            colors = list(range(36))
            colors[27] = colors[26]
            b = Board(tuple(colors), tuple(icons), skills, False, 5, 43 if skills else 0, None)
            self.assertEqual(b.choose(), Move(25, frozenset({19, 24, 25, 26, 27, 31})))
            self.assertEqual(b.impact(26), {26, 27})
            changed = replace(b, icons=("star",)*36, moves=4)
            self.assertFalse(changed.follows(b, b.choose()))
            self.assertTrue(replace(changed, unlocked=True).follows(b, b.choose()))

    def test_counters_must_agree_with_skill_buttons(self):
        image = deal()
        def read():
            return read_board(image, cv2.cvtColor(image, cv2.COLOR_BGR2GRAY))
        b = read()
        self.assertEqual((b.moves, b.progress, b.insight), (10, (0, 40), 0))
        image[156:174, 1095:1106] = digits(11, 18)[1][:, :, None]
        self.assertIsNone(read())
        image[220:302, 1001:1083] = image[353:435, 1001:1083] = 255
        self.assertEqual(read().insight, 10)
        image[340:370, 180:260] = 0
        self.assertIsNone(read())

    def test_skill_cost_and_nonstacking_double(self):
        icons = ("double", "double", "crystal", "star", "thread", "bud") + ("step",)*30
        b = Board(tuple(range(36)), icons, tuple(SKILLS), True, 1, 15, None)
        self.assertEqual(len(list(b.candidates())), 64)
        y = b.rewards(Move(0, frozenset(range(6)), "row"))
        self.assertEqual((y.footprints, y.insight_delta, y.bling, y.thread, y.materials), (0, -8, 40, 2, 2))
        self.assertTrue(b.choose().skill)

    def test_stable_refill_requires_counters_and_target(self):
        b = Board(tuple(range(36)), ("star",)*36, ("column", "row"), False, 3, 12, (51, 60))
        after = replace(b, icons=("thread",)*36, progress=(57, 60))
        move = Move(0, frozenset(range(6)), "row")
        self.assertFalse(after.follows(b, move))
        self.assertTrue(replace(after, insight=2).follows(b, move))
        self.assertFalse(replace(after, insight=2, moves=2).follows(b, move))
        self.assertFalse(replace(after, insight=2, progress=(55, 60)).follows(b, move))
        lucky = replace(after, icons=("ball",)+("star",)*35, progress=None)
        self.assertTrue(lucky.follows(b, Move(0, frozenset(range(9)))))
        self.assertFalse(replace(lucky, moves=2).follows(b, Move(0, frozenset(range(9)))))

    def test_partial_deal_and_hover_are_not_actionable(self):
        image = deal()
        def read():
            return read_board(image, cv2.cvtColor(image, cv2.COLOR_BGR2GRAY))
        self.assertEqual(read().icons[:13], GLYPHS[:13])
        image[110:190, 370:450] = 0
        self.assertIsNone(read())
        image[110:190, 370:450] = (74, 164, 185)
        self.assertIsNone(read())

    def test_remaining_not_button_availability(self):
        for n in (0, 1, 2):
            count, (x, _) = result_action(settlement(n))
            self.assertEqual(count, n)
            self.assertEqual(x > 890, n > 0)
        self.assertIsNone(result_action(settlement(None)))
        g = settlement(0)
        g[175:265] = 0
        self.assertIsNone(result_action(g))
        g = settlement(1)
        g[290:360] = 0
        self.assertIsNone(result_action(g))

    def test_near_spire_checks_confidence_and_distance(self):
        locator = locator_at()
        p = WALK.points[0]
        pose = locator.locate.return_value
        pose.position_reliable, pose.score = True, .88
        pose.x, pose.y, pose.heading = p.x, p.y, None
        self.assertTrue(near(locator, None, p, 12))
        pose.score = .42
        self.assertFalse(near(locator, None, p, 12))
        pose.score, pose.x = .98, p.x + 22
        self.assertFalse(near(locator, None, p, 12))

    def test_three_rounds_restart_twice_and_exit(self):
        image = deal()
        rt = runtime(image)
        pages = [image]
        for count in (2, 1, 0):
            end = cv2.cvtColor(settlement(count), cv2.COLOR_GRAY2BGR)
            # The frame after the settlement click shows that its button has gone.
            pages.extend((image, image, image, end, end, image if count else np.zeros_like(image)))
        rt.capture.side_effect = pages + [np.zeros_like(image)]
        with patch("daily.divination.AccountState.for_runtime") as bind:
            self.assertTrue(Divination(rt).run())
            bind.assert_not_called()
        targets = [call.kwargs["target"] for call in rt.action.call_args_list if call.args[0] == "Click"]
        self.assertEqual(targets[1::2], [[967, 577], [967, 577], [813, 577]])

    def test_failed_skill_selection_does_not_click_board(self):
        image = deal()
        rt = runtime(image)
        with patch.object(Board, "choose", return_value=Move(0, frozenset(range(0, 36, 6)), "column")), \
                patch("daily.divination.time.monotonic", side_effect=range(100)):
            self.assertFalse(Divination(rt).run())
        # The skill button is tried three times; no card is ever clicked.
        self.assertEqual([c.kwargs["target"] for c in rt.action.call_args_list
                          if c.args[0] == "Click"], [[1042, 260]] * 3)

    def test_no_duplicate_click_when_deal_does_not_change(self):
        rt = runtime(deal())
        with patch("daily.divination.time.monotonic", side_effect=range(100)):
            self.assertFalse(Divination(rt).run())
        self.assertEqual([c.args[0] for c in rt.action.call_args_list].count("Click"), 1)
        rt.diagnostic.assert_called_once()

    def test_repeated_budget_cannot_start_third_game(self):
        rt = runtime(deal())
        with patch.object(Divination, "play", return_value=(2, (967, 577))):
            self.assertFalse(Divination(rt).run())
        rt.action.assert_called_once()
        rt.finish.assert_not_called()

    def test_exhausted_clues_exit_and_finish(self):
        rt = runtime(deal())
        with patch.object(Divination, "play", return_value=(0, (813, 577))):
            self.assertTrue(Divination(rt).run())
        rt.action.assert_called_once_with("Click", target=[813, 577], focus_generation=0)
        rt.finish.assert_called_once_with(ENTRY)

    def test_network_notice_is_closed_while_waiting_for_landing(self):
        rt = runtime(np.zeros((720, 1280, 3), np.uint8))
        rt.ui.dismiss_network_notice.return_value = True
        d = Divination(rt)
        with patch("daily.divination.time.monotonic", side_effect=range(40)):
            self.assertTrue(d.wait("落点", lambda _: d.network_dismissed, 10, network=True))
        rt.ui.dismiss_network_notice.assert_called_once_with()
        self.assertEqual(d.network_dismissed, 1)

        # Other waits never look for the notice; one that stays open stops the task.
        rt.ui.dismiss_network_notice.reset_mock()
        with patch("daily.divination.time.monotonic", side_effect=range(40)), \
                self.assertRaises(NavigationError):
            d.wait("落点", lambda _: None, 10)
        rt.ui.dismiss_network_notice.assert_not_called()
        rt.ui.dismiss_network_notice.return_value = False
        with patch("daily.divination.time.monotonic", side_effect=range(40)), \
                self.assertRaisesRegex(NavigationError, "未能关闭"):
            d.wait("落点", lambda _: None, 10, network=True)

    def test_teleport_repeats_only_after_network_notice(self):
        # Each entry: did a notice appear during that teleport, and did it land?
        for tries, landed in (([(False, True)], True), ([(True, False), (False, True)], True),
                              ([(False, False)], False), ([(True, False)] * 3, False)):
            with self.subTest(tries=tries):
                d = Divination(runtime(np.zeros((720, 1280, 3), np.uint8)))
                steps = iter(tries)

                def teleport(_):
                    notice, ok = next(steps)
                    d.network_dismissed += notice
                    if not ok:
                        raise NavigationError("超时，未能确认露珀之家落点")

                with patch.object(d, "teleport_home", side_effect=teleport) as home, \
                        patch.object(d, "after_landing") as walk:
                    if landed:
                        d.travel(Mock(), Mock())
                    else:
                        with self.assertRaises(NavigationError):
                            d.travel(Mock(), Mock())
                self.assertEqual(home.call_count, len(tries))
                self.assertEqual(walk.called, landed)

    def test_completed_account_skips_before_travel(self):
        rt = runtime(np.zeros((720, 1280, 3), np.uint8))
        with patch("daily.divination.AccountState.for_runtime") as bind, \
                patch("daily.divination.game_day", return_value=date(2026, 12, 13)), \
                patch.object(Divination, "enter") as enter:
            bind.return_value.load.return_value = {"observations": {"divination_completed": "2026-12-13"}}
            self.assertTrue(Divination(rt).run())
            enter.assert_not_called()
            bind.return_value.update.assert_not_called()
            rt.action.assert_not_called()

    def test_completion_requires_world_return_and_same_game_day(self):
        day = date(2026, 12, 13)
        for returned, end_day in ((True, day), (False, day), (True, date(2026, 12, 14))):
            with self.subTest(returned=returned, end_day=end_day):
                rt = runtime(np.zeros((720, 1280, 3), np.uint8))
                rt.hit.return_value = returned
                data = {"observations": {"other": 1}}
                with patch("daily.divination.AccountState.for_runtime") as bind, \
                        patch("daily.divination.game_day", side_effect=[day, end_day]), \
                        patch("daily.divination.time.monotonic", side_effect=range(30)), \
                        patch.object(Divination, "enter"), \
                        patch.object(Divination, "play", return_value=(0, (813, 577))):
                    bind.return_value.load.return_value = data
                    bind.return_value.update.side_effect = lambda change: change(data)
                    self.assertEqual(Divination(rt).run(), returned)
                expected = {"other": 1}
                if returned and day == end_day:
                    expected["divination_completed"] = day.isoformat()
                self.assertEqual(data["observations"], expected)

    def test_stop_or_focus_change_cancels_pending_click(self):
        rt = runtime(deal())
        d = Divination(rt)
        d.capture()
        rt.observation_generation.return_value = 1
        with self.assertRaises(NavigationError):
            d.click(CENTERS[0])
        rt.stopped = True
        with self.assertRaises(TaskStopped):
            d.run()
        rt.action.assert_not_called()


    def test_skill_button_clicked_again_only_while_the_plain_board_stays(self):
        board, chosen = deal(), banner()
        for swallowed in (0, 1, 2):
            with self.subTest(swallowed=swallowed):
                rt = runtime(board)
                clicks = screens(rt, board, chosen, swallowed)
                d = Divination(rt)
                d.capture()
                with patch("daily.divination.time.monotonic", side_effect=count()):
                    d.select_skill("square")
                self.assertEqual(clicks, [[1042, 527]] * (swallowed + 1))
                self.assertEqual(rt.log.call_count, swallowed)

    def test_skill_button_stops_after_three_clicks_or_when_the_board_leaves(self):
        board = deal()
        for after, swallowed, made in ((board, 3, 3), (np.zeros_like(board), 0, 1)):
            with self.subTest(clicks=made):
                rt = runtime(board)
                clicks = screens(rt, board, after, swallowed)
                d = Divination(rt)
                d.capture()
                with patch("daily.divination.time.monotonic", side_effect=count()), \
                        self.assertRaisesRegex(NavigationError, "^超时，未能确认灵技目标选择$"):
                    d.select_skill("square")
                self.assertEqual(clicks, [[1042, 527]] * made)

    def test_skill_target_clicked_again_only_while_the_banner_stays(self):
        board, chosen = deal(), banner()
        move = Move(14, frozenset({14}), "square")
        for swallowed in (0, 1, 2, 3):
            with self.subTest(swallowed=swallowed):
                rt = runtime(chosen)
                clicks = screens(rt, chosen, board, swallowed)
                d = Divination(rt)
                d.capture()
                with patch("daily.divination.time.monotonic", side_effect=count()):
                    if swallowed == 3:
                        with self.assertRaisesRegex(NavigationError, "灵技目标点击未生效"):
                            d.cast_skill_target(move)
                    else:
                        d.cast_skill_target(move)
                self.assertEqual(clicks, [list(CENTERS[14])] * min(swallowed + 1, 3))

    def test_spire_clicked_again_only_while_the_map_shows_it(self):
        for swallowed in (0, 1, 2):
            with self.subTest(swallowed=swallowed):
                rt = runtime(spire_map())
                rt.text.return_value = ""
                clicks = screens(rt, spire_map(), panel(), swallowed)
                d = Divination(rt)
                d.capture()
                with patch("daily.divination.time.monotonic", side_effect=count()):
                    self.assertEqual(d.select_spire((530, 443)), ("detail", None))
                self.assertEqual(clicks, [[530, 443]] * (swallowed + 1))

    def test_locked_spire_is_reported_without_clicking_again(self):
        rt = runtime(spire_map())
        rt.text.return_value = "未解锁"
        clicks = screens(rt, spire_map(), spire_map(), 3)
        d = Divination(rt)
        d.capture()
        with patch("daily.divination.time.monotonic", side_effect=count()), \
                self.assertRaisesRegex(NavigationError, "尚未解锁"):
            d.select_spire((530, 443))
        self.assertEqual(clicks, [[530, 443]])

    def test_settlement_button_clicked_again_only_while_the_page_stays(self):
        page, gone = bgr(settlement(0)), np.zeros((720, 1280, 3), np.uint8)
        for name, label, point in (("again", "再来一局", [967, 577]), ("exit", "退出", [813, 577])):
            for swallowed in (0, 1, 2, 3):
                with self.subTest(name=name, swallowed=swallowed):
                    rt = runtime(page)
                    clicks = screens(rt, page, gone, swallowed)
                    d = Divination(rt)
                    d.capture()
                    with patch("daily.divination.time.monotonic", side_effect=count()):
                        if swallowed < 3:
                            d.leave_settlement(name, point)
                        else:
                            with self.assertRaisesRegex(NavigationError, f"^{label}按钮点击未生效，仍停留在结算页$"):
                                d.leave_settlement(name, point)
                    self.assertEqual(clicks, [point] * min(swallowed + 1, 3))
                    self.assertEqual(rt.log.call_count, min(swallowed, 2))

    def test_thread_rounds_leave_each_settlement_through_the_checked_click(self):
        # 12-25: 再来一局 was swallowed after round 1 of a thread run and never repeated.
        page, board = bgr(settlement(0)), deal()
        rt = runtime(page)
        clicks = screens(rt, page, board, 1)
        d = Divination(rt, {"mode": "rounds", "max_rounds": 2})
        d.capture()
        with patch.object(Divination, "play", return_value=(0, (967, 577), (813, 577))), \
                patch("daily.divination.time.monotonic", side_effect=count()):
            d.play_rounds()
        # Round 1: 再来一局 twice (the first is ignored); round 2 is the last: 退出 once.
        self.assertEqual(clicks, [[967, 577], [967, 577], [813, 577]])

    def test_teleport_clicked_again_only_while_the_detail_stays(self):
        shown, gone = panel(), np.zeros((720, 1280, 3), np.uint8)
        for swallowed in (0, 1, 2, 3):
            with self.subTest(swallowed=swallowed):
                rt = runtime(shown)
                clicks = screens(rt, shown, gone, swallowed)
                d = Divination(rt)
                d.capture()
                with patch("daily.divination.time.monotonic", side_effect=count()):
                    d.teleport(detail(d.gray))
                # After the third click the landing wait decides; teleport never raises.
                self.assertEqual(clicks, [[1085, 657]] * min(swallowed + 1, 3))
                self.assertEqual(rt.log.call_count, min(swallowed, 2))

    def test_teleport_judges_the_closed_detail_by_its_name_not_the_button(self):
        shown, gone = panel(), np.zeros((720, 1280, 3), np.uint8)
        g = np.zeros((720, 1280), np.uint8)
        put(g, "destination", 120, 520)
        name_only = bgr(g)
        # count() gives each click three polled frames and one recheck frame.
        for after_click, expected in (
                ([name_only], 2),                       # a polled frame misses the button: keep waiting
                ([shown, shown, shown, name_only], 1)):  # the recheck misses it: nowhere to click
            with self.subTest(expected=expected):
                rt = runtime(shown)
                clicks = screens(rt, shown, gone, 1)
                later, frames = rt.capture.side_effect, iter([shown] + after_click)
                def capture():
                    frame = next(frames, None)
                    return later() if frame is None else frame
                rt.capture.side_effect = capture
                d = Divination(rt)
                d.capture()
                with patch("daily.divination.time.monotonic", side_effect=count()):
                    d.teleport(detail(d.gray))
                self.assertEqual(clicks, [[1085, 657]] * expected)

    def test_stop_during_the_landing_explanation_stays_a_stop(self):
        rt = runtime(np.zeros((720, 1280, 3), np.uint8))
        rt.hit.return_value = True
        locator = locator_at()
        locator.locate.side_effect = TaskStopped("stop")
        d = Divination(rt)
        d.capture()
        with self.assertRaises(TaskStopped):
            d.landing_problem(locator)

    def test_landing_timeout_names_what_the_last_frame_showed(self):
        far = dict(x=150, y=150, score=.9, heading=None, position_reliable=True)
        weak = dict(x=102, y=190, score=.5, heading=None, position_reliable=False)
        black = np.zeros((720, 1280, 3), np.uint8)
        for image, main, pose, expected in (
                (panel(), False, far, "画面仍停留在露珀之家传送详情"),
                (black, False, far, "未识别到游戏主界面"),
                (black, True, far, "已在游戏主界面，小地图位置 (150, 150)，距落点 62，匹配度 0.90"),
                (black, True, weak, "已在游戏主界面，但小地图匹配度 0.50 不足"),
                (black, True, None, "已在游戏主界面，但小地图未能匹配露珀之家街区")):
            with self.subTest(expected=expected):
                rt = runtime(image)
                rt.hit.return_value = main
                locator = locator_at(**(pose or {}))
                if pose is None:
                    locator.locate.side_effect = NavigationError("no match")
                with patch("daily.divination.time.monotonic", side_effect=count(0, 5)), \
                        self.assertRaisesRegex(NavigationError,
                                               "^" + re.escape(f"超时，未能确认露珀之家落点（{expected}）") + "$"):
                    Divination(rt).land(locator)
                rt.action.assert_not_called()

    def test_landing_needs_two_frames_on_the_street(self):
        rt = runtime(np.zeros((720, 1280, 3), np.uint8))
        rt.hit.return_value = True
        locator = locator_at(x=102, y=190, score=.9, heading=None, position_reliable=True)
        with patch("daily.divination.time.monotonic", side_effect=count()):
            Divination(rt).land(locator)
        self.assertEqual(rt.capture.call_count, 2)
        rt.action.assert_not_called()

if __name__ == "__main__":
    unittest.main()
