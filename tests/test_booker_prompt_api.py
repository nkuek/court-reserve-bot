"""The prompt a booking leaves behind: the stored record, the board alert, and the cancel wording."""

import asyncio
import inspect
import unittest
from unittest import mock

from tests.prompt_store_case import COURT, DAY, PID, StoreCase


class AskBookerTest(StoreCase):
    RESULT = {"success": True, "date": DAY, "court_short": "#5C"}

    def setUp(self):
        super().setUp()
        from utils import booker_prompt

        self.bp = booker_prompt
        self.bp_alert = mock.Mock(return_value="id")
        p = mock.patch.object(booker_prompt, "send_alert", self.bp_alert)
        p.start()
        self.addCleanup(p.stop)

    def ask(self, result):
        self.assertFalse(inspect.iscoroutinefunction(self.bp.ask_booker), "ask_booker must answer at once whether its alert went out")
        return self.bp.ask_booker(result)

    def test_a_booking_records_the_prompt_and_queues_one_alert(self):
        self.assertIs(self.ask(dict(self.RESULT)), True)
        self.assertEqual(self.stored()["stage"], "playing")
        self.assertIsNone(self.stored()["answer"])
        [call] = self.bp_alert.call_args_list
        self.assertEqual(call.args[0], "prompt")
        self.assertIn("Sun 12/20", call.args[1])
        self.assertIn("5C", call.args[2])
        self.assertEqual(call.kwargs["alert_id"], f"prompt-{PID}")
        self.assertEqual(call.kwargs["prompt_id"], PID)
        self.assertEqual(call.kwargs["actions"], [{"id": "playing", "label": "I'm playing"}, {"id": "cant_play", "label": "I can't play"}])

    def test_a_store_failure_is_logged_and_does_not_reach_the_run(self):
        with mock.patch.object(self.bp, "record_prompt", side_effect=OSError("disk full")), self.assertLogs(self.bp.log, "ERROR") as logs:
            self.ask(dict(self.RESULT))
        self.assertIn("disk full", logs.output[0])
        self.bp_alert.assert_not_called()

    def test_only_a_listed_booking_makes_a_prompt(self):
        for name, result in [
            ("private", {**self.RESULT, "private": True}),
            ("failed", {**self.RESULT, "success": False}),
            ("no result", None),
            ("no date", {"success": True, "court_short": "#5C"}),
            ("no court", {"success": True, "date": DAY}),
        ]:
            with self.subTest(name):
                self.ask(result)
                self.assertFalse(self.path.exists())
                self.bp_alert.assert_not_called()

    def test_no_signup_app_means_no_prompt(self):
        from utils import signup_app

        with mock.patch.object(signup_app, "is_configured", return_value=False):
            self.ask(dict(self.RESULT))
        self.assertFalse(self.path.exists())
        self.bp_alert.assert_not_called()


class CancelOutcomeWordingTest(StoreCase):
    """Pins the cancel sentences that the board shows."""

    def outcome(self, status):
        return asyncio.run(self.ps.cancel_outcome(DAY, COURT, {"status": status}))

    def test_cancelled(self):
        self.assertEqual(self.outcome("cancelled"), (True, "Cancelled court 5C on Sun 12/20. It's off the sign-up app too."))

    def test_not_found(self):
        self.remove_court.side_effect = OSError("app down")
        self.assertEqual(self.outcome("not_found"), (True, "Your reservation was already gone for court 5C on Sun 12/20. Remove it from the sign-up app by hand."))


if __name__ == "__main__":
    unittest.main()
