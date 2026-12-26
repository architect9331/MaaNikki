"""Task HUD on macOS: card drawing, helper process lifetime and what the agent asks it to show.

Runs on any Mac without the game: python -B scripts/test_macos_hud.py
"""
import ast
import ctypes
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
import game_hud
import macos_hud
import macos_window
import task_control
from navigation import overlay as route_overlay
from navigation import session as navigation_session

CARD = {"badge": "自动运行", "title": "星海拾光 · 收集星光结晶", "subtitle": "", "role": "accent",
        "emphasized": False, "opacity": 0.56}
WINDOWED = (120.0, 104.0, 1280.0, 748.0)


def wait_for(condition, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def windows_on_screen():
    """Every window on screen, front to back, as the window server reports it."""
    cg, cf, _ = macos_window._libs()
    names = {"number": "kCGWindowNumber", "pid": "kCGWindowOwnerPID", "layer": "kCGWindowLayer",
             "sharing": "kCGWindowSharingState", "alpha": "kCGWindowAlpha"}
    array, result = cg.CGWindowListCopyWindowInfo(1, 0), []  # on screen only
    for index in range(cf.CFArrayGetCount(array)):
        info, window = cf.CFArrayGetValueAtIndex(array, index), {}
        for key, name in names.items():
            value = ctypes.c_int32()
            cf.CFNumberGetValue(cf.CFDictionaryGetValue(info, macos_window._cfstr(name)),
                                macos_window._K_CF_NUMBER_SINT32, ctypes.byref(value))
            window[key] = value.value
        bounds = (ctypes.c_double * 4)()
        cg.CGRectMakeWithDictionaryRepresentation(
            cf.CFDictionaryGetValue(info, macos_window._cfstr("kCGWindowBounds")), bounds)
        result.append({**window, "bounds": tuple(bounds)})
    cf.CFRelease(array)
    return result


class FakeWindow:
    """Records what the HUD loop asks the helper process to show."""

    made = []

    def __init__(self, game):
        self.visible, self.calls, self.closed, self.error = False, [], False, None
        FakeWindow.made.append(self)

    def show(self, view, card, *, front, config=0):
        if self.error:
            raise self.error
        self.visible = True
        self.calls.append((view, card, front))

    def hide(self):
        self.visible = False

    def kill(self):
        pass

    def close(self):
        self.closed = True


class GameViewTests(unittest.TestCase):
    def test_title_bar_is_left_out_only_in_windowed_mode(self):
        self.assertEqual(macos_window.game_view(WINDOWED), (120.0, 132.0, 1280.0, 720.0))
        full = (0.0, 0.0, 1920.0, 1080.0)
        self.assertEqual(macos_window.game_view(full), full)
        macbook = (0.0, 0.0, 1512.0, 982.0)  # 14-inch MacBook Pro: too tall for a title bar
        self.assertEqual(macos_window.game_view(macbook), macbook)


class SharedDrawingTests(unittest.TestCase):
    """Runs everywhere: whoever changes the shared HUD drawing on Windows sees the macOS gap."""

    def test_macos_provides_every_gdi_call_the_hud_card_uses(self):
        source = (ROOT / "agent/overlay_style.py").read_text(encoding="utf-8")
        used = set(re.findall(r'bind\(\s*gdi,\s*"(\w+)"', source))
        tree = ast.parse((ROOT / "agent/macos_hud.py").read_text(encoding="utf-8"))
        factory = next(node for node in tree.body if getattr(node, "name", "") == "_core_text_gdi")
        provided = {keyword.arg for node in ast.walk(factory) if isinstance(node, ast.Call)
                    and getattr(node.func, "id", "") == "SimpleNamespace" for keyword in node.keywords}
        self.assertIn("TextOutW", used)
        self.assertEqual(used - provided, set(), "add these to _core_text_gdi in agent/macos_hud.py")


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class CardTests(unittest.TestCase):
    def test_card_is_centred_and_text_is_drawn(self):
        blank, _, _ = macos_hud.render_card({**CARD, "title": " "}, 2560, 1440)
        pixels, x, y = macos_hud.render_card(CARD, 2560, 1440)
        self.assertAlmostEqual(x + pixels.shape[1] / 2, 1280, delta=2)
        self.assertLess(y, 20)
        self.assertGreater(pixels.shape[1], blank.shape[1])
        # Near-white title glyphs; the card itself is dark.
        self.assertGreater(int((pixels[..., :3].min(axis=-1) > 170).sum()), 500)
        # Premultiplied: no colour above its alpha.
        self.assertTrue((pixels[..., :3].max(axis=-1) <= pixels[..., 3]).all())

    def test_second_line_and_long_text(self):
        one, _, _ = macos_hud.render_card(CARD, 2560, 1440)
        two, _, _ = macos_hud.render_card({**CARD, "subtitle": "第二行"}, 2560, 1440)
        self.assertGreater(two.shape[0], one.shape[0])
        long, _, _ = macos_hud.render_card({**CARD, "title": "很长的步骤说明" * 30}, 2560, 1440)
        self.assertLess(long.shape[1], 1000)


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class HelperProcessTests(unittest.TestCase):
    def test_helper_exits_by_itself_when_the_agent_is_gone(self):
        window = macos_hud.HudWindow(1)
        self.addCleanup(window.close)
        self.assertIsNone(window._process.poll())
        window._process.stdin.close()  # what the agent's death does to the pipe
        self.assertEqual(window._process.wait(timeout=20), 0)

    def test_close_ends_the_helper(self):
        window = macos_hud.HudWindow(1)
        self.assertIn(window._process.pid, macos_window.OVERLAY_PIDS)
        window.close()
        self.assertIsNotNone(window._process.returncode)
        self.assertNotIn(window._process.pid, macos_window.OVERLAY_PIDS)

    def test_helper_leaves_with_the_agent_even_without_seeing_stdin_close(self):
        # A second process keeps the pipe open, like a helper too stuck to read it.
        agent = (
            "import os, subprocess, sys; sys.path.insert(0, sys.argv[1]); import macos_hud\n"
            "window = macos_hud.HudWindow(1)\n"
            "holder = subprocess.Popen(['sleep', '20'], pass_fds=[window._process.stdin.fileno()],"
            " stdout=subprocess.DEVNULL)\n"
            "print(window._process.pid, holder.pid, flush=True)\n"
            "os._exit(0)\n")
        output = subprocess.run([sys.executable, "-B", "-c", agent, str(ROOT / "agent")],
                                stdout=subprocess.PIPE, text=True, timeout=20).stdout
        helper, holder = map(int, output.split())
        self.addCleanup(os.kill, holder, signal.SIGKILL)
        self.assertTrue(wait_for(lambda: not macos_window.process_alive(helper), timeout=15))

    def test_overlay_windows_never_count_as_the_frontmost_app(self):
        front = macos_window.frontmost_pid()
        if front is None:
            self.skipTest("no window on screen")
        behind = [w for w in windows_on_screen() if w["layer"] == 0 and w["pid"] != front and w["alpha"] == 1
                  and w["bounds"][2] >= 200 and w["bounds"][3] >= 120]
        with patch.object(macos_window, "OVERLAY_PIDS", {front}):
            found = macos_window.frontmost_pid()
        self.assertNotEqual(found, front)
        if behind:  # skipping our window must go on to the next one, not end the search
            self.assertIsNotNone(found)

    def test_dead_helper_is_reported(self):
        window = macos_hud.HudWindow(1)
        window._process.kill()
        window._process.wait()
        with self.assertRaises(OSError):
            window.show((0, 0, 1280, 720), CARD, front=True)
        with self.assertRaises(OSError):
            window.hide()
        window.close()


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class RealPanelTests(unittest.TestCase):
    """What the window server says about the real panel. Shows two small cards for a few seconds."""

    VIEW = (60.0, 160.0, 640.0, 360.0)

    def panel(self, game_window):
        window = macos_hud.HudWindow(game_window)
        self.addCleanup(window.close)
        return window

    def find(self, window):
        return next((w for w in windows_on_screen() if w["pid"] == window._process.pid), None)

    def shown(self, window, **expected):
        """The panel, once it is on screen with these values."""
        self.assertTrue(wait_for(lambda: expected.items() <= (self.find(window) or {"pid": 0}).items(), 10),
                        (expected, self.find(window)))
        return self.find(window)

    def setUp(self):
        if macos_window.frontmost_pid() is None:
            self.skipTest("no window on screen")

    def test_place_level_and_visible_to_remote_desktops(self):
        hud = self.panel(0)
        hud.show(self.VIEW, CARD, front=True)
        panel = self.shown(hud, layer=3, sharing=1)  # kCGWindowSharingReadOnly: captures see it
        x, y, width, height = panel["bounds"]
        self.assertAlmostEqual(x + width / 2, 60 + 640 / 2, delta=2)
        self.assertTrue(160 - 8 <= y <= 160 + 20, y)
        self.assertTrue(10 < height < 60 and 60 < width < 640, (width, height))
        hud.show((160.0, 260.0, 640.0, 360.0), CARD, front=True)
        self.assertTrue(wait_for(lambda: abs(self.find(hud)["bounds"][0] - x - 100) <= 1
                                 and abs(self.find(hud)["bounds"][1] - y - 100) <= 1))
        hud.hide()
        self.assertTrue(wait_for(lambda: self.find(hud) is None))

    def test_clicks_go_through(self):
        hud = self.panel(0)
        hud.show(self.VIEW, CARD, front=True)
        panel = self.shown(hud, layer=3)
        x, y, width, height = panel["bounds"]
        macos_hud._call(macos_hud._class("NSApplication"), "sharedApplication")  # else every hit is 0
        screens = macos_hud._call(macos_hud._class("NSScreen"), "screens")
        primary = macos_hud._call(macos_hud._call(screens, "objectAtIndex:", 0, types=(ctypes.c_ulong,)),
                                  "frame", result=macos_hud._Rect)
        # Start right below the window in front of the card: other apps, or the lock screen, may
        # have invisible windows covering everything.
        order = [w["number"] for w in windows_on_screen()]
        above = ([0] + order)[order.index(panel["number"])]
        hit = macos_hud._call(
            macos_hud._class("NSWindow"), "windowNumberAtPoint:belowWindowWithWindowNumber:",
            Point(x + width / 2, primary.h - y - height / 2), above,
            result=ctypes.c_long, types=(Point, ctypes.c_long))
        self.assertIn(hit, order)
        self.assertNotEqual(hit, panel["number"])

    def test_paused_card_stays_directly_above_the_game_window(self):
        game = self.panel(0)  # stands in for the game: a normal window
        game.show(self.VIEW, CARD, front=False)
        game_number = self.shown(game, layer=0)["number"]
        other = self.panel(game_number)  # a window in front of the game, which the card must not cover
        hud = self.panel(game_number)

        def directly_above():
            order = [w["pid"] for w in windows_on_screen()]
            pids = hud._process.pid, game._process.pid
            return all(pid in order for pid in pids) and order.index(pids[1]) - order.index(pids[0]) == 1

        other.show(self.VIEW, CARD, front=False)
        self.shown(other, layer=0)
        hud.show(self.VIEW, CARD, front=False)
        self.assertTrue(wait_for(directly_above, 10))
        self.shown(hud, layer=0)
        order = [w["pid"] for w in windows_on_screen()]
        self.assertLess(order.index(other._process.pid), order.index(hud._process.pid))
        time.sleep(macos_hud.REORDER_INTERVAL)
        game.show(self.VIEW, CARD, front=False)  # the game comes forward again, over the card
        self.assertTrue(wait_for(lambda: not directly_above()))
        hud.show(self.VIEW, CARD, front=False)  # same state: sent again after the interval
        self.assertTrue(wait_for(directly_above))

    def hud_with_a_hung_helper(self):
        """A HUD whose helper stopped reading, with a full pipe."""
        info = {"pid": 7, "onscreen": True, "bounds": self.VIEW}
        for target, name, value in (
            (macos_window, "window_info", lambda window: info),
            (macos_window, "frontmost_pid", lambda: 7),
            (game_hud, "_MACOS_WINDOW_FAILED", False),
            (game_hud, "write_message", lambda *args: None),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        hud = game_hud.GameHudOverlay(5, mode_setting="adaptive")
        self.addCleanup(hud.close)
        self.assertTrue(wait_for(lambda: hud._macos_window is not None and hud._macos_window.visible))
        helper = hud._macos_window._process
        os.kill(helper.pid, signal.SIGSTOP)
        for size in (512, 1):  # up to the last free byte
            try:
                while os.write(helper.stdin.fileno(), b" " * size):
                    pass
            except BlockingIOError:
                pass
        return hud, helper

    def test_closing_the_hud_does_not_wait_for_a_hung_helper(self):
        hud, helper = self.hud_with_a_hung_helper()
        hud.set_task("写不进去")
        time.sleep(0.5)
        started = time.monotonic()
        hud.close()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertFalse(hud._thread.is_alive())
        self.assertIsNotNone(helper.returncode)
        self.assertFalse(game_hud._MACOS_WINDOW_FAILED)

    def test_a_hung_helper_is_ended_without_anyone_closing_the_hud(self):
        with patch.object(macos_hud, "WRITE_TIMEOUT", 0.3):
            hud, helper = self.hud_with_a_hung_helper()
            hud.set_task("写不进去")
            self.assertTrue(wait_for(lambda: not hud._thread.is_alive()))
        self.assertIsNotNone(helper.returncode)
        self.assertTrue(game_hud._MACOS_WINDOW_FAILED)


class Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class HudLoopTests(unittest.TestCase):
    def setUp(self):
        self.info = {"pid": 7, "onscreen": True, "bounds": WINDOWED}
        self.front = 7
        for target, name, value in (
            (macos_hud, "HudWindow", FakeWindow),
            (macos_window, "window_info", lambda window: self.info),
            (macos_window, "frontmost_pid", lambda: self.front),
            (game_hud, "_MACOS_WINDOW_FAILED", False),
            (game_hud, "_MACOS_HELPER_LINGER", 1.0),
            (game_hud, "write_message", lambda *args: None),
            (FakeWindow, "made", []),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.hud = game_hud.acquire_game_hud(99, 5, mode_setting="adaptive")
        self.addCleanup(self.hud.close)
        self.assertTrue(wait_for(lambda: FakeWindow.made and FakeWindow.made[0].visible))
        self.window = FakeWindow.made[0]

    def last(self):
        return self.window.calls[-1] if self.window.calls else (None, {}, None)

    def test_task_and_step_are_shown_over_the_game_view(self):
        self.hud.set_context(control_mode="pause", task_label="星海拾光", step_text="正在传送。")
        self.assertTrue(wait_for(lambda: self.last()[1].get("title") == "星海拾光 · 正在传送"))
        view, card, front = self.last()
        self.assertEqual(view, macos_window.game_view(WINDOWED))
        self.assertEqual(card["badge"], "自动运行")
        self.assertTrue(front)

    def test_leaving_the_game_hides_it_and_a_pause_stays_on_the_game_window(self):
        self.hud.set_task("星海拾光")
        self.assertTrue(wait_for(lambda: self.window.visible))
        self.front = 8
        self.assertTrue(wait_for(lambda: not self.window.visible))
        self.hud.set_paused(True, reason="切回窗口后继续")
        self.assertTrue(wait_for(lambda: self.window.visible))
        self.assertEqual((self.last()[1]["badge"], self.last()[2]), ("已暂停", False))
        self.info = {**self.info, "onscreen": False}
        self.assertTrue(wait_for(lambda: not self.window.visible))

    def test_closed_game_ends_the_hud(self):
        self.info = None
        self.assertTrue(wait_for(lambda: not self.hud.alive()))
        self.assertTrue(self.window.closed)
        self.assertFalse(game_hud._MACOS_WINDOW_FAILED)

    def test_the_hud_thread_ends_while_a_task_holds_the_registry(self):
        with game_hud._HUD_REGISTRY_LOCK:  # a task replacing the HUD holds it while joining the thread
            self.info = None
            self.assertTrue(wait_for(lambda: not self.hud._thread.is_alive()))
        self.info = {"pid": 7, "onscreen": True, "bounds": WINDOWED}
        replacement = game_hud.acquire_game_hud(99, 5, mode_setting="adaptive")
        self.addCleanup(replacement.close)
        self.assertIsNot(replacement, self.hud)

    def test_input_checks_never_wait_for_the_hud_thread(self):
        answers = []
        check = threading.Thread(target=lambda: answers.append(self.hud.in_use()), daemon=True)
        with self.hud._lock:  # what the HUD thread holds while it works on the state
            check.start()
            check.join(1.0)
            self.assertEqual(answers, [True])

    def test_card_goes_away_between_tasks_but_the_helper_is_reused(self):
        self.hud.set_context(task_label="星海拾光", step_text="旧步骤")
        self.hud.set_route("旧路线")
        self.assertTrue(wait_for(lambda: self.last()[1].get("title") == "旧路线"))
        game_hud.release_game_hud(99)
        self.assertTrue(wait_for(lambda: not self.window.visible))
        self.assertTrue(self.hud.alive())
        self.assertIs(game_hud.acquire_game_hud(99, 5, mode_setting="adaptive"), self.hud)
        self.assertTrue(wait_for(lambda: self.window.visible))
        self.assertEqual(self.last()[1]["title"], "自动任务")  # nothing left of the last task
        time.sleep(2.0)
        self.assertTrue(self.window.visible)
        game_hud.release_game_hud(99)
        self.assertTrue(wait_for(lambda: not self.hud.alive(), 5))
        self.assertTrue(self.window.closed)
        self.assertEqual(len(FakeWindow.made), 1)

    def test_a_running_task_never_keeps_using_an_idle_hud(self):
        session = task_control.ForegroundSession(SimpleNamespace())
        session._tasker_key, session._hud = 99, self.hud
        session._hud_mode_setting, session._focus_lost_mode = lambda: "adaptive", lambda: "pause"
        session.set_task_label("星海拾光")
        self.assertIs(session.ensure_hud(5), self.hud)
        game_hud.release_game_hud(99)
        self.assertTrue(wait_for(lambda: not self.window.visible))
        # The next task could not read the window id when it started, but its pause check can.
        self.assertIs(session.ensure_hud(5), self.hud)
        self.assertTrue(wait_for(lambda: self.window.visible))
        self.assertEqual(self.last()[1]["title"], "星海拾光")

    def test_a_hud_that_cannot_start_never_stops_a_task(self):
        session = task_control.ForegroundSession(SimpleNamespace())
        session._tasker_key = 98
        session._hud_mode_setting, session._focus_lost_mode = lambda: "adaptive", lambda: "pause"
        with patch.object(game_hud, "GameHudOverlay", side_effect=AttributeError("WinDLL")) as start:
            self.assertIsNone(session.ensure_hud(5))
            self.assertIsNone(session.ensure_hud(5))
        self.assertEqual(start.call_count, 1)

    def test_a_new_game_window_replaces_the_hud_without_a_delay(self):
        started = time.monotonic()
        replacement = game_hud.acquire_game_hud(99, 6, mode_setting="adaptive")
        self.addCleanup(replacement.close)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertIsNot(replacement, self.hud)
        self.assertTrue(wait_for(lambda: self.window.closed))
        self.assertIs(game_hud._HUD_BY_TASKER[99], replacement)

    def test_no_helper_without_a_card_or_a_game_window(self):
        quiet = game_hud.acquire_game_hud(98, 5, mode_setting="reason_only")
        self.addCleanup(quiet.close)
        quiet.set_task("星海拾光")
        time.sleep(0.3)
        self.assertEqual(len(FakeWindow.made), 1)
        quiet.set_paused(True, reason="切回窗口后继续")
        self.assertTrue(wait_for(lambda: len(FakeWindow.made) == 2))
        self.info = None
        gone = game_hud.acquire_game_hud(97, 5, mode_setting="always")
        self.assertTrue(wait_for(lambda: gone is None or not gone.alive()))
        self.assertEqual(len(FakeWindow.made), 2)
        self.assertFalse(game_hud._MACOS_WINDOW_FAILED)

    def test_helper_failure_disables_the_hud_instead_of_restarting_it(self):
        self.window.error = OSError("gone")
        self.hud.set_task("星海拾光")
        self.assertTrue(wait_for(lambda: not self.hud.alive()))
        self.assertTrue(self.window.closed)
        self.assertIsNone(game_hud.acquire_game_hud(99, 5, mode_setting="adaptive"))


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class RouteLineTests(unittest.TestCase):
    def setUp(self):
        self.lines = []
        self.hud = SimpleNamespace(
            alive=lambda: True,
            set_route=lambda title, subtitle="", **_: self.lines.append((title, subtitle)),
            clear_route=lambda: self.lines.append(None))
        self.pose = SimpleNamespace(x=0.0, y=0.0, heading=0.0, position_reliable=True)

    def overlay(self, mode):
        spec = SimpleNamespace(center=(0, 0), radius=1, scale=1, id="test")
        result = route_overlay.RouteMinimapOverlay(5, spec, hud_sink=self.hud, initial_mode=mode)
        self.addCleanup(result.close)
        return result

    def test_route_progress_reaches_the_hud_without_a_route_window(self):
        overlay = self.overlay("full")
        points = [SimpleNamespace(x=3.0, y=4.0, radius=1.0, jump=False, action="collect")] * 3
        overlay.publish_route(SimpleNamespace(points=points, document={"title": "测试路线"}, id="r"), 1, self.pose)
        self.assertEqual(self.lines[-1], ("测试路线 · 第 2/3 点", "目标：采集（距 5.0）"))
        # is_presenting would let the navigator blame dark frames on the overlay.
        self.assertFalse(overlay.is_presenting())
        overlay.close()
        self.assertIsNone(self.lines[-1])
        self.assertFalse(any(t.name == "route-minimap-overlay" for t in threading.enumerate()))

    def create_navigator(self):
        runtime = SimpleNamespace(
            controller=None, capture=None, pause=None,
            ui=SimpleNamespace(walking=None, lightspot_jump_ready=None))
        teleporter = SimpleNamespace(
            inputs=SimpleNamespace(hwnd=5), player_location=None,
            locator=SimpleNamespace(spec=SimpleNamespace(center=(0, 0), radius=1, scale=1, id="test")))
        return navigation_session.create_navigator(runtime, teleporter, wasd_mode=True)

    def test_a_task_stopped_while_the_navigator_is_built_leaves_no_overlay(self):
        with patch.object(navigation_session._engine, "Navigator", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.create_navigator()
        self.assertFalse(any(t.name == "route-minimap-overlay" for t in threading.enumerate()))

    def test_walking_goes_on_without_a_route_line_that_cannot_start(self):
        with patch.object(navigation_session._engine, "Navigator") as navigator, \
                patch.object(navigation_session, "write_message"), \
                patch.object(navigation_session, "RouteMinimapOverlay", side_effect=AttributeError("WinDLL")):
            self.assertIs(self.create_navigator(), navigator.return_value)
        self.assertIsNone(navigator.call_args.kwargs["overlay"])

    def test_route_line_follows_the_overlay_setting(self):
        self.overlay("off").publish_status("请打开大地图")
        self.assertFalse(any(self.lines))

    def test_recording_shows_the_mac_marker_keys(self):
        from daily.route_studio import HOTKEY_HINT, HOTKEY_LABELS
        self.overlay("full").publish_recording([(0, 0)], [], self.pose, keys=HOTKEY_HINT)
        self.assertEqual(self.lines[-1], ("正在录制 · 1 采样 · 0 标记", HOTKEY_HINT))
        self.assertTrue(all(label in HOTKEY_HINT for label in HOTKEY_LABELS))


if __name__ == "__main__":
    unittest.main()
