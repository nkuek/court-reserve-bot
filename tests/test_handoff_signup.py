"""handoff_outcome's sign-up app updates: the booker comes off the session on every transfer, before any booker change."""

import asyncio
import inspect
import io
import os
import unittest
import urllib.error
from unittest import mock

from utils import prompt_store, signup_app

APP_ENV = {"SIGNUP_APP_URL": "https://signup.example", "SIGNUP_BOT_TOKEN": "t", "SIGNUP_BOOKER_NAME": "Nick"}
DAY, COURT, NAME = "2026-12-20", "7A", "Bo Chen"


class HandoffOutcomeTest(unittest.TestCase):
    def setUp(self):
        # One parent mock records the order of the two sign-up app calls.
        self.app = mock.Mock()
        for p in (
            mock.patch.dict(os.environ, APP_ENV),
            mock.patch.object(signup_app, "set_booker_playing", self.app.set_booker_playing),
            mock.patch.object(signup_app, "hand_off_court", self.app.hand_off_court),
            mock.patch.object(signup_app, "rosters", return_value=[]),
            mock.patch.object(signup_app, "players", return_value=[]),
        ):
            p.start()
            self.addCleanup(p.stop)

    def outcome(self, still_mine, **kw):
        result = {"status": "transferred", "reservation": "r1", "still_mine": still_mine}
        return asyncio.run(prompt_store.handoff_outcome(DAY, COURT, NAME, result, **kw))

    def test_a_transfer_that_stays_on_the_account_takes_the_booker_off_and_keeps_the_booker(self):
        text = self.outcome(True)
        self.assertEqual(self.app.mock_calls, [mock.call.set_booker_playing(DAY, False, COURT)])
        self.assertEqual(text, "Handed court 7A on Sun 12/20 to Bo Chen. The reservation stays under your account, so the bot keeps managing it.")

    def test_a_transfer_off_the_account_takes_the_booker_off_then_records_the_new_booker(self):
        text = self.outcome(False)
        self.assertEqual(self.app.mock_calls, [mock.call.set_booker_playing(DAY, False, COURT), mock.call.hand_off_court(DAY, COURT, NAME)])
        self.assertNotIn("sign-up app", text)

    def test_a_booker_already_off_the_list_is_not_taken_off_again(self):
        # A prompt's hand-off takes the booker off before its job, so the outcome must be told.
        self.assertIn("booker_off", inspect.signature(prompt_store.handoff_outcome).parameters)
        self.outcome(False, booker_off=True)
        self.assertEqual(self.app.mock_calls, [mock.call.hand_off_court(DAY, COURT, NAME)])

    def test_a_sign_up_app_failure_is_named_in_the_message_and_still_records_the_booker(self):
        self.app.set_booker_playing.side_effect = urllib.error.HTTPError("u", 404, "Not Found", {}, io.BytesIO(b"{}"))
        with self.assertLogs("utils.prompt_store", "WARNING"):
            text = self.outcome(False)
        self.assertTrue(text.startswith("Handed court 7A on Sun 12/20 to Bo Chen. The reservation moved"), text)
        self.assertTrue(text.endswith(" The sign-up app didn't update: it didn't take you off the session (HTTP 404)."), text)
        self.app.hand_off_court.assert_called_once_with(DAY, COURT, NAME)

    def test_a_failed_booker_record_names_the_exceptions_first_line(self):
        self.app.hand_off_court.side_effect = OSError("connection reset\nsecond line")
        with self.assertLogs("utils.prompt_store", "WARNING"):
            text = self.outcome(False)
        self.assertTrue(text.endswith(" The sign-up app didn't update: it didn't record Bo Chen as the booker (connection reset)."), text)

    def test_a_failure_while_the_court_stays_mine_is_named_too(self):
        self.app.set_booker_playing.side_effect = RuntimeError("timed out")
        with self.assertLogs("utils.prompt_store", "WARNING"):
            text = self.outcome(True)
        self.assertIn("so the bot keeps managing it. The sign-up app didn't update: it didn't take you off the session (timed out).", text)

    def test_an_unconfigured_app_is_left_alone(self):
        with mock.patch.dict(os.environ, {"SIGNUP_BOT_TOKEN": ""}):
            for still_mine in (True, False):
                with self.subTest(still_mine=still_mine):
                    self.assertNotIn("sign-up app", self.outcome(still_mine))
        self.assertEqual(self.app.mock_calls, [])

    def test_a_failed_hand_off_touches_nothing(self):
        for result in ({"status": "already_out"}, {"status": "unmatched", "reason": "no member"}, {"status": "error", "error": "x"}):
            with self.subTest(status=result["status"]):
                asyncio.run(prompt_store.handoff_outcome(DAY, COURT, NAME, result))
        self.assertEqual(self.app.mock_calls, [])

    def test_a_failed_sign_up_update_keeps_the_hand_off_ok(self):
        self.app.set_booker_playing.side_effect = RuntimeError("down")
        with mock.patch.object(prompt_store.roster_loop, "run_jobs", mock.AsyncMock(return_value=[{"status": "transferred", "still_mine": True}])):
            with self.assertLogs("utils.prompt_store", "WARNING"):
                ok, text, _ = asyncio.run(prompt_store.run_handoff(DAY, COURT, NAME))
        self.assertTrue(ok)
        self.assertIn("didn't take you off the session (down)", text)


if __name__ == "__main__":
    unittest.main()
