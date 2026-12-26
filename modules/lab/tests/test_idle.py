"""When an open session gives up the GPU lease (wb_lab.idle): the rule alone, on a clock of the test's."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "core"), str(ROOT / "modules" / "lab"), str(ROOT / "sdk" / "python")]

from wb_lab import idle  # noqa: E402


class Rule(unittest.TestCase):
    def setUp(self):
        self.now, self.waits = 1000.0, ["wb play riven:default driver"]
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.trace = Path(folder.name) / "touched"
        self.rule = self.make()
        self.rule.console("[Server thread/INFO]: CubicLab joined the game")

    def make(self, why=None):
        return idle.Idle(lambda: self.waits, [self.trace], "CubicLab", why, wall=lambda: self.now,
                         steady=lambda: self.now)

    def after(self, seconds: float, **look):
        self.now += seconds
        return self.rule.look(**look)[0]

    def test_it_warns_after_a_minute_and_gives_up_after_two(self):
        self.assertIsNone(self.after(59))
        self.assertEqual(self.after(1), "warn")
        self.assertIsNone(self.after(59))
        self.assertEqual(self.rule.look(), (None, self.waits))
        self.now += 1
        self.assertEqual(self.rule.look(), ("give", self.waits))

    def test_a_taker_that_comes_late_still_leaves_the_whole_notice(self):
        self.waits = []
        self.assertIsNone(self.after(3600))
        self.waits = ["another"]
        self.assertEqual(self.after(1), "warn")
        self.assertIsNone(self.after(59))
        self.assertEqual(self.after(1), "give")

    def test_a_touch_a_hold_a_running_request_and_a_taker_that_left_each_end_the_warning(self):
        def touch():
            self.trace.touch()
            os.utime(self.trace, (self.now, self.now))

        def hold():
            self.rule.held = True

        def leave():
            self.waits = []
        for end, look in ((touch, {}), (lambda: None, {"busy": True}), (leave, {}), (hold, {})):
            self.waits = ["another"]
            self.assertEqual(self.after(300), "warn")
            end()
            self.assertEqual(self.after(0, **look), "keep")
        self.assertIsNone(self.after(9999))  # held

    def test_a_request_that_may_still_run_counts_until_it_ends(self):
        self.trace.touch()
        os.utime(self.trace, (self.now + 600, self.now + 600))
        self.assertIsNone(self.after(600))
        self.assertIsNone(self.after(59))
        self.assertEqual(self.after(1), "warn")

    def test_what_cannot_be_told_keeps_the_card(self):
        self.rule = self.make()  # its player never joined
        self.assertIsNone(self.after(9999))
        self.rule = self.make(why="a person may be at it")
        self.rule.console(": CubicLab joined the game")
        self.assertIsNone(self.after(9999))

    def test_a_second_player_is_somebody_playing(self):
        self.rule.console("[Server thread/INFO]: Somebody joined the game")
        self.assertIsNone(self.after(9999))
        self.assertIn("Somebody joined", self.rule.why)


if __name__ == "__main__":
    unittest.main()
