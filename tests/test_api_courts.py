"""GET /courts, GET /courts/players, POST /courts/cancel, POST /courts/handoff, and POST /courts/leave against the real backend, with the sign-up app and the job runner faked."""

import asyncio
import importlib.util
import io
import json
import os
import tempfile
import threading
import types
import urllib.error
from pathlib import Path
from unittest import mock

from tests.test_api_routes import QUIET, RoutesCase, wait_for

ROWS = [
    {"date": "2026-12-18", "start": "18:00", "end": "20:00", "court": "5C", "bookedBy": "Nick", "takenBy": None, "offered": False, "players": 4, "waitlist": 1},
    {"date": "2026-12-20", "start": "09:00", "end": "11:00", "court": "7A", "bookedBy": "Nick", "takenBy": "Bo", "offered": True, "players": 3, "waitlist": 0},
]
# What GET /courts serves for ROWS: each row gains `mine`, and APP_ENV's booker booked both.
SERVED = [{**r, "mine": True} for r in ROWS]
# What the app's GET /bot/players sends: the roster, then the waitlist, each row flagged.
PLAYERS = [
    {"name": "Nick", "waitlisted": False, "crName": "Nick Kuek"},
    {"name": "Bo", "waitlisted": False, "crName": "Bo Chen"},
    {"name": "Ann", "waitlisted": False, "crName": ""},
    {"name": "Cy", "waitlisted": True, "crName": "Cy Diaz"},
]
APP_ENV = {"SIGNUP_APP_URL": "https://signup.example", "SIGNUP_BOT_TOKEN": "t", "SIGNUP_BOOKER_NAME": "Nick"}


class CourtsCase(RoutesCase):
    def setUp(self):
        super().setUp()
        from utils import prompt_store, roster_loop, signup_app
        from utils.api import backend

        self.assertTrue(hasattr(signup_app, "booked_courts"), "signup_app.booked_courts is missing")
        self.ps = prompt_store
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "booker_prompts.json"
        self.booked = mock.Mock(return_value=ROWS)
        self.remove = mock.Mock()
        self.hand_off = mock.Mock()
        self.set_booker = mock.Mock()
        self.real_set_booker = signup_app.set_booker_playing
        self.players = mock.Mock(return_value=PLAYERS)
        self.rosters = mock.Mock(return_value=[])
        self.run_jobs = mock.AsyncMock(return_value=[{"status": "cancelled", "reservation": "r1"}])
        self.store_alerts = mock.Mock(return_value="id")
        self.quiet = mock.Mock(return_value=False)
        self.clock = [1000.0]
        for p in (
            mock.patch.dict(os.environ, APP_ENV),
            mock.patch.object(signup_app, "booked_courts", self.booked),
            mock.patch.object(signup_app, "remove_court", self.remove),
            mock.patch.object(signup_app, "hand_off_court", self.hand_off),
            mock.patch.object(signup_app, "set_booker_playing", self.set_booker),
            mock.patch.object(signup_app, "players", self.players),
            mock.patch.object(signup_app, "rosters", self.rosters),
            mock.patch.object(roster_loop, "run_jobs", self.run_jobs),
            mock.patch.object(prompt_store, "STORE_PATH", self.store),
            mock.patch.object(prompt_store, "send_alert", self.store_alerts),
            mock.patch.object(prompt_store, "_quiet_now", self.quiet),
            # Only the backend's clock, since the loop and the server read the real one.
            mock.patch.object(backend, "time", types.SimpleNamespace(monotonic=lambda: self.clock[0])),
        ):
            p.start()
            self.addCleanup(p.stop)
        prompt_store._reset_for_tests()
        self.addCleanup(prompt_store._reset_for_tests)

    def notes(self):
        return [c.args for c in self.store_alerts.call_args_list if c.args[0] == "cancel_note"]


class ListTest(CourtsCase):
    def test_lists_the_apps_booked_courts_for_the_range(self):
        status, out = self.call("GET", "/courts?from=2026-12-17&to=2026-12-31")
        self.assertEqual((status, out), (200, {"courts": SERVED}))
        self.booked.assert_called_once_with("2026-12-17", "2026-12-31")

    def test_mine_is_true_only_where_the_booker_booked_the_court(self):
        # The board shows Cancel and Hand off only where mine is true.
        booked_by = ["nICK", "Bo", None, "Nick Kuek", ""]
        self.booked.return_value = [{**ROWS[0], "court": f"{i}A", "bookedBy": b} for i, b in enumerate(booked_by)]
        status, out = self.call("GET", "/courts?from=2026-12-17")
        self.assertEqual(status, 200)
        self.assertEqual([(c["bookedBy"], c["mine"]) for c in out["courts"]], list(zip(booked_by, [True, False, False, False, False])))

    def test_a_missing_bound_is_left_to_the_apps_default(self):
        self.call("GET", "/courts")
        self.call("GET", "/courts?to=2026-12-31")
        self.assertEqual([c.args for c in self.booked.call_args_list], [("", ""), ("", "2026-12-31")])

    def test_an_unconfigured_app_answers_an_empty_list_and_asks_nothing(self):
        with mock.patch.dict(os.environ, {"SIGNUP_BOT_TOKEN": ""}):
            status, out = self.call("GET", "/courts?from=2026-12-17&to=2026-12-31")
        self.assertEqual((status, out), (200, {"courts": [], "configured": False}))
        self.booked.assert_not_called()

    def test_a_range_is_cached_for_60_seconds(self):
        path = "/courts?from=2026-12-17&to=2026-12-31"
        first = self.call("GET", path)
        self.clock[0] += 59
        self.booked.return_value = ROWS[:1]
        self.assertEqual(self.call("GET", path), first)
        self.assertEqual(self.booked.call_count, 1)
        # Another range is its own entry.
        self.assertEqual(self.call("GET", "/courts?from=2026-12-18&to=2026-12-31")[1], {"courts": SERVED[:1]})
        self.clock[0] += 2
        self.assertEqual(self.call("GET", path)[1], {"courts": SERVED[:1]})
        self.assertEqual(self.booked.call_count, 3)

    def test_expired_ranges_leave_the_cache(self):
        for day in range(17, 24):
            self.call("GET", f"/courts?from=2026-12-{day}")
            self.clock[0] += 61
        self.assertEqual(list(self.srv._httpd.backend._courts_cache), ["2026-12-23.."])

    def test_a_failed_read_is_not_cached(self):
        self.booked.side_effect = [OSError("app down"), ROWS]
        status, out = self.call("GET", "/courts?from=2026-12-17")
        self.assertEqual((status, out["error"]), (502, "upstream"))
        self.assertIn("app down", out["message"])
        self.assertEqual(self.call("GET", "/courts?from=2026-12-17"), (200, {"courts": SERVED}))

    def test_a_malformed_date_is_400_before_the_app(self):
        for query in ("from=12/17/2026", "to=20261231", "from=2026-02-30"):
            with self.subTest(query=query):
                self.assertEqual(self.call("GET", f"/courts?{query}")[1]["error"], "bad_request")
        self.booked.assert_not_called()

    def test_the_apps_refusal_of_a_range_is_400_with_its_reason(self):
        body = io.BytesIO(json.dumps({"error": "Ask for 60 days or fewer."}).encode())
        self.booked.side_effect = urllib.error.HTTPError("u", 400, "Bad Request", {}, body)
        status, out = self.call("GET", "/courts?from=2026-12-01&to=2027-03-01")
        self.assertEqual((status, out["error"]), (400, "bad_request"))
        self.assertIn("Ask for 60 days or fewer.", out["message"])


class PlayersTest(CourtsCase):
    def test_lists_the_sessions_players_other_than_the_booker(self):
        status, out = self.call("GET", "/courts/players?date=2026-12-20&court=7a")
        self.assertEqual((status, out), (200, {"players": [
            {"name": "Bo", "crName": "Bo Chen", "waitlisted": False},
            {"name": "Ann", "crName": "Ann", "waitlisted": False},
            {"name": "Cy", "crName": "Cy Diaz", "waitlisted": True},
        ]}))
        self.players.assert_called_once_with("2026-12-20", "7A")

    def test_the_booker_is_dropped_in_any_letter_case(self):
        self.players.return_value = [{"name": "nICK", "waitlisted": False, "crName": "Nick Kuek"}, *PLAYERS[1:2]]
        out = self.call("GET", "/courts/players?date=2026-12-20&court=7A")[1]
        self.assertEqual([p["name"] for p in out["players"]], ["Bo"])

    def test_waitlisted_follows_the_apps_flag(self):
        self.players.return_value = [{"name": "Bo", "crName": "Bo Chen", "waitlisted": True}, {"name": "Cy", "crName": "Cy Diaz"}]
        out = self.call("GET", "/courts/players?date=2026-12-20&court=7A")[1]
        self.assertEqual([(p["name"], p["waitlisted"]) for p in out["players"]], [("Bo", True), ("Cy", False)])

    def test_a_bad_date_or_court_is_400_before_the_app(self):
        for query in ("court=7A", "date=12/20/2026&court=7A", "date=2026-11-01&court=7A", "date=2026-12-20", "date=2026-12-20&court=9Z"):
            with self.subTest(query=query):
                status, out = self.call("GET", f"/courts/players?{query}")
                self.assertEqual((status, out["error"]), (400, "bad_request"))
        self.players.assert_not_called()

    def test_an_unconfigured_app_answers_an_empty_list_and_asks_nothing(self):
        with mock.patch.dict(os.environ, {"SIGNUP_BOT_TOKEN": ""}):
            status, out = self.call("GET", "/courts/players?date=2026-12-20&court=7A")
        self.assertEqual((status, out), (200, {"players": [], "configured": False}))
        self.players.assert_not_called()

    def test_an_app_failure_is_502_upstream(self):
        body = io.BytesIO(json.dumps({"error": "No session on that date."}).encode())
        for failure in (OSError("app down"), urllib.error.HTTPError("u", 404, "Not Found", {}, body)):
            with self.subTest(failure=failure):
                self.players.side_effect = failure
                status, out = self.call("GET", "/courts/players?date=2026-12-20&court=7A")
                self.assertEqual((status, out["error"]), (502, "upstream"))
        self.assertIn("No session on that date.", out["message"])


class CancelTest(CourtsCase):
    def test_cancel_runs_the_cancel_job_then_takes_the_court_off_the_app(self):
        status, out = self.call("POST", "/courts/cancel", {"date": "2026-12-18", "court": "#5c"})
        self.assertEqual((status, out["ok"], out["status"]), (200, True, "cancelled"))
        self.assertEqual(out["message"], "Cancelled court 5C on Fri 12/18. It's off the sign-up app too.")
        self.run_jobs.assert_awaited_once_with([{"action": "cancel", "date": "2026-12-18", "court": "5C"}])
        self.remove.assert_called_once_with("2026-12-18", "5C")
        self.assertEqual(self.notes(), [("cancel_note", "Court 5C on Fri 12/18", out["message"])])

    def test_a_failed_cancel_is_not_ok_and_leaves_the_app_alone(self):
        self.run_jobs.return_value = [{"status": "error", "error": "Still booked after cancelling"}]
        status, out = self.call("POST", "/courts/cancel", {"date": "2026-12-18", "court": "5C"})
        self.assertEqual((status, out["ok"], out["status"]), (200, False, "error"))
        self.remove.assert_not_called()
        # The claim went with the job, so a retry runs.
        self.run_jobs.return_value = [{"status": "cancelled"}]
        self.assertTrue(self.call("POST", "/courts/cancel", {"date": "2026-12-18", "court": "5C"})[1]["ok"])

    def test_a_court_another_job_holds_is_busy_and_starts_nothing(self):
        self.ps.record_prompt("2026-12-18", "5C")
        self.ps._claim_court("2026-12-18", "5C", "handoff")
        for path, body in (("/courts/cancel", {"date": "2026-12-18", "court": "5C"}), ("/courts/handoff", {"date": "2026-12-18", "court": "5C", "to": "Bo Chen"})):
            with self.subTest(path=path):
                status, out = self.call("POST", path, body)
                self.assertEqual((status, out["error"]), (409, "busy"))
                self.assertEqual(out["message"], "The handoff of court 5C is still running. Try again in a minute.")
        self.run_jobs.assert_not_awaited()
        self.assertEqual(self.ps._state["prompts"]["2026-12-18-5C"]["pending_action"], "handoff")

    def test_a_court_with_no_prompt_is_busy_while_a_cancel_of_it_runs(self):
        release = threading.Event()

        async def held(jobs):
            await asyncio.to_thread(release.wait, 5)
            return [{"status": "cancelled"}]

        self.run_jobs.side_effect = held
        first = {}
        t = threading.Thread(target=lambda: first.update(out=self.call("POST", "/courts/cancel", {"date": "2026-12-18", "court": "5C"})))
        t.start()
        wait_for(lambda: self.run_jobs.await_count == 1)
        status, out = self.call("POST", "/courts/handoff", {"date": "2026-12-18", "court": "5C", "to": "Bo Chen"})
        self.assertEqual((status, out["error"]), (409, "busy"))
        # Another court is not held.
        self.assertEqual(self.call("POST", "/courts/cancel", {"date": "2026-12-18", "court": "7A"})[0], 200)
        release.set()
        t.join(10)
        self.assertEqual(first["out"][1]["status"], "cancelled")
        self.assertEqual(self.run_jobs.await_count, 2)

    def test_a_job_past_the_hop_answers_504_and_still_finishes(self):
        from utils.api import backend

        release = threading.Event()

        async def held(jobs):
            await asyncio.to_thread(release.wait, 5)
            return [{"status": "cancelled"}]

        self.run_jobs.side_effect = held
        # The faked job blocks on an event the test sets only after the 504, so the short limit cannot race.
        with mock.patch.object(backend, "COURT_JOB_HOP_TIMEOUT_S", 0.3):  # flake-lint: job blocks until released
            status, out = self.call("POST", "/courts/cancel", {"date": "2026-12-18", "court": "5C"})
        self.assertEqual((status, out["error"]), (504, "timeout"))
        self.assertIn("still running", out["message"])
        release.set()
        wait_for(lambda: self.notes())
        self.remove.assert_called_once_with("2026-12-18", "5C")
        self.assertEqual(self.call("POST", "/courts/cancel", {"date": "2026-12-18", "court": "5C"})[0], 200)

    def test_a_held_court_stays_busy_when_the_prompt_store_cannot_be_read(self):
        self.ps._claim_court("2026-12-18", "5C", "cancel")
        with mock.patch.object(self.ps, "_state_now", side_effect=OSError("disk gone")):
            status, out = self.call("POST", "/courts/cancel", {"date": "2026-12-18", "court": "5C"})
        self.assertEqual((status, out["error"]), (409, "busy"))
        self.run_jobs.assert_not_awaited()

    def test_a_free_court_is_cancelled_when_the_prompt_store_cannot_be_read(self):
        with mock.patch.object(self.ps, "_state_now", side_effect=OSError("disk gone")):
            status, out = self.call("POST", "/courts/cancel", {"date": "2026-12-18", "court": "5C"})
        self.assertEqual((status, out["ok"]), (200, True))
        self.run_jobs.assert_awaited_once()

    def test_the_quiet_window_refuses_and_starts_nothing(self):
        self.quiet.return_value = True
        for path, body in (("/courts/cancel", {"date": "2026-12-18", "court": "5C"}), ("/courts/handoff", {"date": "2026-12-18", "court": "5C", "to": "Bo Chen"})):
            with self.subTest(path=path):
                status, out = self.call("POST", path, body)
                self.assertEqual((status, out["error"]), (409, "quiet_window"))
                self.assertIn("retry_at", out)
        self.run_jobs.assert_not_awaited()

    def test_a_bad_body_is_400(self):
        for body in ({"court": "5C"}, {"date": "2026-12-18"}, {"date": "2026-12-18", "court": "9Z"}, {"date": "2026-11-01", "court": "5C"}):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", "/courts/cancel", body)[1]["error"], "bad_request")
        self.run_jobs.assert_not_awaited()

    def test_a_cancel_drops_the_cached_list(self):
        self.call("GET", "/courts?from=2026-12-17")
        self.call("POST", "/courts/cancel", {"date": "2026-12-18", "court": "5C"})
        self.booked.return_value = ROWS[1:]
        self.assertEqual(self.call("GET", "/courts?from=2026-12-17")[1], {"courts": SERVED[1:]})


class HandoffTest(CourtsCase):
    def handoff(self, result, to="Bo Chen"):
        self.run_jobs.return_value = [result]
        return self.call("POST", "/courts/handoff", {"date": "2026-12-20", "court": "7A", "to": to})

    def test_a_transfer_off_the_account_records_the_new_booker(self):
        status, out = self.handoff({"status": "transferred", "reservation": "r1", "still_mine": False}, to=" Bo Chen ")
        self.assertEqual((status, out["ok"], out["status"], out["stillMine"]), (200, True, "transferred", False))
        # Ann has no CourtReserve name on file, and Cy is waitlisted.
        self.run_jobs.assert_awaited_once_with([{"action": "transfer", "date": "2026-12-20", "court": "7A", "to": "Bo Chen", "players": [{"name": "Ann", "crName": ""}]}])
        self.hand_off.assert_called_once_with("2026-12-20", "7A", "Bo Chen")
        self.assertEqual(len(self.notes()), 1)

    def test_a_transfer_that_stays_on_the_account_leaves_the_app_alone(self):
        status, out = self.handoff({"status": "transferred", "reservation": "r1", "still_mine": True})
        self.assertEqual((out["ok"], out["status"], out["stillMine"]), (True, "transferred", True))
        self.hand_off.assert_not_called()

    def test_each_other_outcome_says_whether_the_court_is_still_mine(self):
        for result, ok, mine in (
            ({"status": "already_out"}, True, False),
            ({"status": "not_found"}, False, False),
            ({"status": "unmatched", "reason": "no CourtReserve member by that name"}, False, True),
            ({"status": "error", "error": "timeout"}, False, True),
        ):
            with self.subTest(status=result["status"]):
                status, out = self.handoff(result)
                self.assertEqual((status, out["ok"], out["status"], out["stillMine"]), (200, ok, result["status"], mine))
        self.hand_off.assert_not_called()

    def test_a_missing_player_is_400(self):
        for to in (None, "", "  ", 5):
            with self.subTest(to=to):
                status, out = self.call("POST", "/courts/handoff", {"date": "2026-12-20", "court": "7A", **({} if to is None else {"to": to})})
                self.assertEqual((status, out["error"]), (400, "bad_request"))
        self.run_jobs.assert_not_awaited()


class LeaveTest(CourtsCase):
    def leave(self, date="2026-12-20", court="7a"):
        return self.call("POST", "/courts/leave", {"date": date, "court": court})

    def test_leave_takes_the_booker_off_the_session_and_runs_no_job(self):
        status, out = self.leave()
        self.assertEqual((status, out), (200, {"ok": True, "message": "Took you off 7A on Sun 12/20 in the sign-up app."}))
        self.set_booker.assert_called_once_with("2026-12-20", False, "7A")
        self.run_jobs.assert_not_awaited()

    def test_leave_sends_the_booker_body_to_the_app(self):
        from utils import signup_app

        request = mock.Mock(return_value={"ok": True, "playing": False})
        self.set_booker.side_effect = self.real_set_booker
        with mock.patch.object(signup_app, "_request", request):
            status, _ = self.leave(court="5C")
        self.assertEqual(status, 200)
        request.assert_called_once_with("POST", "/bot/booker", {"date": "2026-12-20", "court": "5C", "name": "Nick", "playing": False})

    def test_a_bad_date_or_court_is_400_before_the_app(self):
        for date, court in (("2026-13-01", "7A"), ("2020-01-01", "7A"), ("2026-12-20", "9Z"), ("2026-12-20", None)):
            with self.subTest(date=date, court=court):
                status, out = self.leave(date, court)
                self.assertEqual((status, out["error"]), (400, "bad_request"))
        self.set_booker.assert_not_called()

    def test_no_session_in_the_app_is_404_that_does_not_read_as_an_old_bot(self):
        self.set_booker.side_effect = urllib.error.HTTPError("u", 404, "Not Found", {}, io.BytesIO(b'{"error": "No session on that date."}'))
        status, out = self.leave()
        self.assertEqual((status, out["error"]), (404, "not_found"))
        self.assertFalse(out["message"].startswith("No route for"), out["message"])
        self.assertIn("No session on that date.", out["message"])

    def test_any_other_app_failure_is_502(self):
        for err in (urllib.error.HTTPError("u", 500, "x", {}, io.BytesIO(b"oops")), OSError("connection refused\nmore")):
            with self.subTest(err=err):
                self.set_booker.side_effect = err
                status, out = self.leave()
                self.assertEqual((status, out["error"]), (502, "upstream"))
                self.assertNotIn("\n", out["message"])

    def test_an_unconfigured_app_is_refused_and_asks_nothing(self):
        with mock.patch.dict(os.environ, {"SIGNUP_APP_URL": ""}):
            status, out = self.leave()
        self.assertEqual((status, out["error"]), (503, "unavailable"))
        self.set_booker.assert_not_called()

    def test_a_leave_drops_the_cached_list(self):
        self.call("GET", "/courts")
        self.leave()
        self.call("GET", "/courts")
        self.assertEqual(self.booked.call_count, 2)

    def test_the_quiet_window_does_not_apply(self):
        self.quiet.return_value = True
        self.now = QUIET
        status, _ = self.leave()
        self.assertEqual(status, 200)
        self.set_booker.assert_called_once()


class BookedCourtsClientTest(CourtsCase):
    def test_booked_courts_asks_the_app_for_the_range(self):
        self.assertIsNotNone(importlib.util.find_spec("utils.signup_app"))
        from utils import signup_app

        mock.patch.stopall()
        request = mock.Mock(return_value={"courts": ROWS})
        with mock.patch.object(signup_app, "_request", request):
            self.assertEqual(signup_app.booked_courts("2026-12-17", "2026-12-31"), ROWS)
            signup_app.booked_courts()
        self.assertEqual([c.args for c in request.call_args_list], [("GET", "/bot/courts?from=2026-12-17&to=2026-12-31"), ("GET", "/bot/courts")])
