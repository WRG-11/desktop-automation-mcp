"""What an interrupted action reports about input that was already emitted.

The tools re-verify the target between input events. When that check refuses
mid-action, earlier events have reached the window and cannot be un-sent, so
the refusal must not claim that nothing was sent: a client that trusts such a
message retries and enters the input twice.

Real `server.py`/`input_.py`/`visibility.py` code runs; only the Win32 layer
is faked via `fake_platform.py`.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from desktop_automation_mcp import audit, errors, platform_win32, server
from fake_platform import FakeWin32Platform

HWND = 42
RIVAL_HWND = 99
EXE = r"C:\fake\interrupted-app.exe"
RECT = (0, 0, 200, 200)
TEXT = "wxyz"

NOTHING_SENT = "no action was sent."
MAY_HAVE_BEEN_SENT = "part of the input may already have been sent"
DO_NOT_RETRY = "do not retry blindly"


def _lose_foreground(fake):
    fake.set_foreground(RIVAL_HWND)


def _close(fake):
    fake.close_window(HWND)


def _cover(fake):
    fake.bring_to_front(RIVAL_HWND)


INTERRUPTIONS = (
    (_lose_foreground, errors.TargetNotForegroundError),
    (_close, errors.TargetStaleError),
    (_cover, errors.TargetOccludedError),
)


class InterruptedInputReportTests(unittest.TestCase):
    def _start(self, *, text_mode=None):
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("DESKTOP_AUTOMATION_")
        }
        env.update(
            DESKTOP_AUTOMATION_ALLOWED_TITLES="*Interrupted*",
            DESKTOP_AUTOMATION_ALLOWED_PROCESS_PATHS=EXE,
            DESKTOP_AUTOMATION_ALLOWED_ACTIONS="text,key,drag,click",
        )
        if text_mode:
            env["DESKTOP_AUTOMATION_TEXT_MODE"] = text_mode
        self._patch(patch.dict(os.environ, env, clear=True))
        self._patch(patch.object(server.time, "sleep"))
        fake = FakeWin32Platform()
        fake.add_window(HWND, 100, "Interrupted app", RECT, 1111, EXE)
        fake.add_window(RIVAL_HWND, 200, "Other", RECT, 2222, r"C:\fake\other.exe")
        fake.set_foreground(HWND)
        fake.patch_into(self)
        self.confirm = self._patch(patch.object(server, "consume_confirmation"))
        audit.clear_events()
        self.addCleanup(audit.clear_events)
        return fake

    def _patch(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def _after_calls(self, fake, name, count, change):
        """Run `change(fake)` once `count` calls of a Win32 function returned."""
        real = getattr(fake, f"_fake_{name}")
        calls = {"n": 0}

        def counted(*args):
            result = real(*args)
            calls["n"] += 1
            if calls["n"] == count:
                change(fake)
            return result

        self._patch(
            patch.object(platform_win32.user32, name, side_effect=counted),
        )

    def _refused(self, error_type, call):
        with self.assertRaises(error_type) as ctx:
            call()
        self.assertIs(type(ctx.exception), error_type)
        rows = audit.read_events()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["denial_reason"], str(ctx.exception))
        return str(ctx.exception), rows[0]["outcome"]

    def _assert_interrupted(self, message, outcome):
        self.assertNotIn(NOTHING_SENT, message)
        self.assertIn(MAY_HAVE_BEEN_SENT, message)
        self.assertIn(DO_NOT_RETRY, message)
        self.assertEqual(outcome, audit.OUTCOME_ERROR)

    def _assert_nothing_sent(self, message, outcome):
        self.assertTrue(message.endswith(NOTHING_SENT), message)
        self.assertNotIn(MAY_HAVE_BEEN_SENT, message)
        self.assertEqual(outcome, audit.OUTCOME_DENIED)

    @staticmethod
    def _text():
        return server.send_text(hwnd=HWND, text=TEXT, confirmation_token="tok")

    @staticmethod
    def _keys():
        return server.send_key_sequence(
            hwnd=HWND, keys=[{"key": "a"}, {"key": "b"}, {"key": "c"}], hold_ms=0
        )

    @staticmethod
    def _drag():
        return server.drag_window(
            hwnd=HWND,
            start_x=10,
            start_y=10,
            path=[[20, 20]],
            end_x=40,
            end_y=40,
            confirmation_token="tok",
        )

    @staticmethod
    def _double_click():
        return server.double_click_window(hwnd=HWND, x=10, y=10)

    # -- interrupted after input started ---------------------------------
    def test_text_interrupted_midway(self):
        for change, error_type in INTERRUPTIONS:
            with self.subTest(error=error_type.__name__):
                fake = self._start()
                fake.after_sends(2, change)
                report = self._refused(error_type, self._text)
                self._assert_interrupted(*report)
                # One character (down + up) went out, the rest never did.
                self.assertEqual(len(fake.sendinput_calls), 2)
                self.assertEqual(fake.held_keys(), [])
                self.doCleanups()

    def test_wm_char_text_interrupted_midway(self):
        fake = self._start(text_mode="wm_char")
        self._after_calls(fake, "PostMessageW", 1, _lose_foreground)
        report = self._refused(errors.TargetNotForegroundError, self._text)
        self._assert_interrupted(*report)
        self.assertEqual(len(fake.posted_messages), 1)

    def test_key_sequence_interrupted_midway(self):
        fake = self._start()
        fake.after_sends(2, _lose_foreground)
        report = self._refused(errors.TargetNotForegroundError, self._keys)
        self._assert_interrupted(*report)
        self.assertEqual(len(fake.sendinput_calls), 2)
        self.assertEqual(fake.held_keys(), [])

    def test_drag_interrupted_at_every_later_check(self):
        # Mouse events of this drag, in order: cursor at start, button down,
        # cursor at the waypoint, cursor at the end. A check follows each.
        for emitted in (1, 2, 3, 4):
            with self.subTest(emitted=emitted):
                fake = self._start()
                self._after_calls(fake, "mouse_event", emitted, _lose_foreground)
                report = self._refused(errors.TargetNotForegroundError, self._drag)
                self._assert_interrupted(*report)
                released = fake.mouse_events.count(server.MOUSEEVENTF_LEFTUP)
                self.assertEqual(released, 0 if emitted == 1 else 1)
                self.assertEqual(len(fake.mouse_events), emitted + released)
                self.doCleanups()

    def test_double_click_interrupted_after_the_first_click(self):
        # Mouse events in order: cursor move, first down, first up, second
        # down, second up. The last check sits between the two clicks.
        for change, error_type in INTERRUPTIONS:
            with self.subTest(error=error_type.__name__):
                fake = self._start()
                self._after_calls(fake, "mouse_event", 3, change)
                report = self._refused(error_type, self._double_click)
                self._assert_interrupted(*report)
                self.assertEqual(
                    fake.mouse_events,
                    [
                        server.MOUSEEVENTF_MOVE,
                        server.MOUSEEVENTF_LEFTDOWN,
                        server.MOUSEEVENTF_LEFTUP,
                    ],
                )
                self.doCleanups()

    def test_text_interrupted_by_an_unparsable_policy_number(self):
        # The policy file is re-read at every check, so an edit can land
        # between two characters.
        fake = self._start()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        policy_file = Path(folder.name) / "policy.json"
        policy = {
            "application": {
                "executable_path": EXE,
                "title_patterns": ["*Interrupted*"],
                "allowed_actions": ["text"],
            }
        }
        policy_file.write_text(json.dumps(policy), encoding="utf-8")
        for name in ("TITLES", "PROCESS_PATHS", "ACTIONS"):
            del os.environ[f"DESKTOP_AUTOMATION_ALLOWED_{name}"]
        os.environ["DESKTOP_AUTOMATION_POLICY_FILE"] = str(policy_file)
        too_long = '{"application": ' + "9" * 5000 + "}"
        fake.after_sends(
            2, lambda _: policy_file.write_text(too_long, encoding="utf-8")
        )
        report = self._refused(errors.TargetStaleError, self._text)
        self._assert_interrupted(*report)
        self.assertEqual(len(fake.sendinput_calls), 2)

    # -- refused before any input ----------------------------------------
    def test_double_click_refused_before_the_first_click(self):
        # Moving the cursor is not counted as input for the click tools.
        fake = self._start()
        self._after_calls(fake, "mouse_event", 1, _lose_foreground)
        report = self._refused(errors.TargetNotForegroundError, self._double_click)
        self._assert_nothing_sent(*report)
        self.assertEqual(fake.mouse_events, [server.MOUSEEVENTF_MOVE])

    def test_refusal_before_the_first_event_still_says_nothing_was_sent(self):
        for name, text_mode, call in (
            ("text", None, self._text),
            ("wm_char", "wm_char", self._text),
            ("drag", None, self._drag),
        ):
            for change, error_type in INTERRUPTIONS:
                if name == "drag" and change is _close:
                    # A closed window already fails while the drag resolves
                    # its points, with a platform error of its own.
                    continue
                with self.subTest(path=name, error=error_type.__name__):
                    fake = self._start(text_mode=text_mode)
                    # The token is consumed after the shared entry gate and
                    # before the action's own first check.
                    self.confirm.side_effect = lambda *_: change(fake)
                    self._assert_nothing_sent(*self._refused(error_type, call))
                    self.assertEqual(fake.sendinput_calls, [])
                    self.assertEqual(fake.posted_messages, [])
                    self.assertEqual(fake.mouse_events, [])
                    self.doCleanups()

    def test_key_sequence_refused_before_the_first_key(self):
        fake = self._start()
        self._patch(
            patch.object(
                server,
                "_require_confirmation_token",
                side_effect=lambda *_: _lose_foreground(fake),
            )
        )
        report = self._refused(errors.TargetNotForegroundError, self._keys)
        self._assert_nothing_sent(*report)
        self.assertEqual(fake.sendinput_calls, [])

    def test_report_does_not_carry_the_text(self):
        secret = "correct horse battery"
        fake = self._start()
        fake.after_sends(8, _lose_foreground)
        message, _ = self._refused(
            errors.TargetNotForegroundError,
            lambda: server.send_text(hwnd=HWND, text=secret, confirmation_token="tok"),
        )
        for fragment in ("corr", "horse", "battery"):
            self.assertNotIn(fragment, message)


if __name__ == "__main__":
    unittest.main()
