"""Offline startup tests: python/python.exe -B scripts/test_start_game.py."""
import os
from pathlib import Path
import re
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
os.environ.setdefault("MAAFW_BINARY_PATH", str(ROOT / "maafw"))
from action import start_game


class Frame(str):
    """Page name standing in for a 720p screenshot."""

    size, shape = 1, (720, 1280, 3)


class FakeGame:
    """A game whose input lands only after ``stall`` seconds, beside an NPC that F talks to."""

    def __init__(self, page, *, stall=0.0, lines=3, choice="离开", esc_closes=()):
        self.page, self.lines, self.choice, self.esc_closes = page, lines, choice, esc_closes
        self.now, self.stall, self.fade_until = 0.0, stall, 0.0
        self.queue, self.sent, self.logs = [], [], []
        self.stopped = False
        self.controller = Mock()
        self.controller.post_screencap.return_value.wait.return_value = SimpleNamespace(
            succeeded=True, get=self._screenshot)
        self.invalidate_frame = Mock()
        self.check_focus = Mock(return_value=False)
        self.background_mode = Mock(return_value=False)
        self.ui = Mock()
        self.ui.asset.return_value = None
        self.evidence = Mock()
        self._focus_generation = 0

    def monotonic(self):
        return self.now

    def pause(self, seconds):
        self.now += seconds
        self._settle()
        return True

    def _settle(self):
        if self.page == "fade" and self.now >= self.fade_until:
            self.page = "main"
        if self.now >= self.stall:
            pending, self.queue = self.queue, []
            for item in pending:
                self._apply(item)

    def _apply(self, item):
        if item == "skip":
            if self.page == "reward":
                self.page = "main"
            elif self.page == "main":
                self.page = "dialogue"
            elif self.page == "dialogue":
                self.lines -= 1
                if self.lines <= 0:
                    self.page = "choice" if self.choice else "main"
        elif item == "menu":
            if self.page in self.esc_closes:
                self.page = "main"
        elif item == "leave" and self.page == "choice":
            self.page, self.fade_until = "fade", self.now + 1.5
        elif item == "back" and self.page == "shop":
            self.page = "main"

    def _send(self, item):
        self.sent.append(item)
        self.queue.append(item)
        self._settle()

    def key(self, name, delay=.35):
        self._send(name)
        return self.pause(delay)

    def action(self, name, *, target, **_):
        assert name == "Click"
        self._send("back" if target == start_game._PAGE_BACK_POINT else "leave")
        return True

    def _screenshot(self):
        self.now += .05
        self._settle()
        return Frame(self.page)

    def hit(self, node, *, image=None):
        return {"MaaNikki_MainDetected": "main", "MaaNikki_RewardLayer": "reward"}.get(node) == image

    def _rows(self, roi, image):
        if roi == start_game._DIALOGUE_SKIP_ROI and image == "dialogue":
            return "/O跳过"
        if roi == start_game._DIALOGUE_CHOICE_ROI and image == "choice":
            return self.choice
        if roi == start_game._PAGE_TITLE_ROI and image == "shop":
            return "“心暖暖的”时装店"
        return ""

    def text(self, roi, expected=".+", image=None):
        found = self._rows(roi, image)
        return found if found and re.search(expected, found) else ""

    def recognize(self, node, fields=None, image=None):
        found = self.text(fields["roi"], fields["expected"], image)
        return SimpleNamespace(
            hit=bool(found), all_results=[], filtered_results=[],
            best_result=SimpleNamespace(box=[900, 400, 80, 24], text=found, score=.9) if found else None)

    def validate_frame(self, image):
        return None

    def main(self):
        return self.page == "main"

    def log(self, message, **_):
        self.logs.append(message)

    def diagnostic(self, *_, **__):
        return None


def start(game):
    clock = SimpleNamespace(monotonic=game.monotonic)
    action = start_game.StartGameAction.__new__(start_game.StartGameAction)
    action.stop_reason = None
    context = Mock()
    tall = SimpleNamespace(
        ensure_16_9_window=lambda *_, **__: None, heal_16_9_window=lambda *_, **__: None,
        is_resolution_adjustment_blocked=lambda: False)
    with patch.object(start_game, "time", clock), \
            patch.object(start_game, "require_game_frame", lambda image: image), \
            patch.object(start_game, "is_clipped_game_frame", lambda *_: False), \
            patch.object(start_game, "_entry_menu_visible", lambda *_: False), \
            patch.object(start_game, "write_json"), \
            patch.object(start_game, "logs_dir", lambda *_: Mock(__truediv__=lambda *_: Mock(
                __truediv__=lambda *_: "record"))), \
            patch.dict(sys.modules, {"tall_window": tall}):
        # bootstrap=True finishes on the home page without account binding.
        return action._run_startup_loop(context, {}, game, 120, True, True)


class StartupTests(unittest.TestCase):
    def test_stalled_reward_gets_one_press(self):
        game = FakeGame("reward", stall=3.5)
        self.assertTrue(start(game))
        self.assertEqual(game.sent, ["skip"])

    def test_press_is_repeated_when_reward_stays(self):
        game = FakeGame("reward")
        original, dropped = game._apply, []

        def drop_first(item):
            if item == "skip" and not dropped:
                dropped.append(item)
                return
            original(item)

        game._apply = drop_first
        self.assertTrue(start(game))
        self.assertEqual(game.sent, ["skip", "skip"])

    def test_npc_dialogue_is_left(self):
        game = FakeGame("dialogue", lines=12)
        self.assertTrue(start(game))
        self.assertEqual(game.sent, ["skip"] * 12 + ["leave"])

    def test_dialogue_never_picks_an_unknown_choice(self):
        game = FakeGame("choice", choice="开始占卜")
        self.assertFalse(start(game))
        self.assertEqual(set(game.sent), {"menu"})

    def test_shop_uses_back_button_only_after_esc(self):
        game = FakeGame("shop")
        self.assertTrue(start(game))
        self.assertEqual(game.sent, ["menu", "back"])

    def test_page_closed_by_esc_is_not_clicked(self):
        game = FakeGame("shop", esc_closes=("shop",))
        self.assertTrue(start(game))
        self.assertEqual(game.sent, ["menu"])


if __name__ == "__main__":
    unittest.main()
