"""A hand-off saves the court's other players on the CourtReserve reservation before it replaces the booker.

Both entry points run the real transfer against a fake reservation, which logs each save in order.
"""

import asyncio
import io
import tempfile
import urllib.error
from datetime import date
from pathlib import Path
from unittest import mock

from tests.prompt_store_case import COURT, DAY, PID, StoreCase
from tests.test_api_courts import CourtsCase
from utils import cr_roster

NAMES = ("Nick Kuek", "Ann Lee", "Bo Chen", "Cy Park", "Di Fox", "Ed Orr", "Flo Kim", "Gus Ray")
ORGS = {name: str(100 + i) for i, name in enumerate(NAMES)}


def row(name, waitlisted=False, cr=None):
    return {"name": name.split()[0], "crName": name if cr is None else cr, "waitlisted": waitlisted}


SIGNUPS = [row("Nick Kuek"), row("Ann Lee"), row("Bo Chen"), row("Cy Park"), row("Di Fox", waitlisted=True), {**row("Zed", cr="Zed"), "waitlisted": None}]


class FakeCourtReserve:
    """One reservation under the bot's account. saves lists each accepted change."""

    def __init__(self, players=("Nick Kuek", "Placeholder #1", "Placeholder #2", "Placeholder #3")):
        self.players = list(players)
        self.saves = []
        self.full_at = None
        self.edit_error = self.swap_error = None
        self.drops = set()
        self.booked = True

    def org(self, name):
        return ORGS.get(name, name)

    def find_reservation(self, page, day, court):
        return "r1" if self.booked else None

    def current_players(self, page, rid):
        return {"self": "m100", "start": "", "players": [{"org": self.org(n), "member": f"m{self.org(n)}", "name": n} for n in self.players]}

    def search(self, page, user, query):
        return [{"FullName": n, "MemberOrgId": o, "MemberId": f"m{o}"} for n, o in ORGS.items() if n == query]

    def edit(self, page, rid, remove, adds):
        if self.edit_error:
            raise self.edit_error
        after = [n for n in self.players if self.org(n) not in remove] + list(adds.values())
        if self.full_at and len(after) > self.full_at:
            raise cr_roster.Rejected("Edit", 0, f"No more than {self.full_at} players are allowed")
        if len(after) < cr_roster.MIN_PLAYERS:
            raise cr_roster.Rejected("Edit", 0, "Too few players")
        self.players = [n for n in after if n not in self.drops]
        self.saves.append(("edit", sorted(adds.values())))

    def swap(self, page, rid, out_org, in_member):
        if self.swap_error:
            raise self.swap_error
        name = next(n for n, o in ORGS.items() if f"m{o}" == in_member)
        self.players = [name if self.org(n) == out_org else n for n in self.players]
        self.saves.append(("swap", name))
        self.booked = False

    async def run_jobs(self, jobs):
        [job] = jobs
        return [cr_roster.transfer(None, date.fromisoformat(job["date"]), job["court"], job["to"], job.get("players"))]

    def install(self, case):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        for name, value in (
            ("find_reservation", self.find_reservation), ("current_players", self.current_players), ("_search", self.search),
            ("edit", self.edit), ("swap", self.swap), ("CACHE_PATH", Path(tmp.name) / "cr_members.json"),
        ):
            p = mock.patch.object(cr_roster, name, value)
            p.start()
            case.addCleanup(p.stop)


class RouteTest(CourtsCase):
    def setUp(self):
        super().setUp()
        self.cr = FakeCourtReserve()
        self.cr.install(self)
        self.run_jobs.side_effect = self.cr.run_jobs
        self.players.return_value = SIGNUPS

    def handoff(self, to="Bo Chen"):
        status, out = self.call("POST", "/courts/handoff", {"date": "2026-12-20", "court": "7A", "to": to})
        self.assertEqual(status, 200)
        # The alert is the only place the app shows a finished hand-off's message.
        [note] = self.notes()
        self.assertEqual(note[2], out["message"])
        return out

    def test_the_others_are_saved_before_the_booker_is_replaced(self):
        out = self.handoff()
        self.assertEqual(self.cr.saves, [("edit", ["Ann Lee", "Cy Park"]), ("swap", "Bo Chen")])
        self.assertNotIn("Nick Kuek", self.cr.players)
        self.assertEqual((out["ok"], out["status"], out["stillMine"]), (True, "transferred", False))
        self.assertIn("Added to the reservation: Ann Lee, Cy Park.", out["message"])
        self.assertIn("Not added: Zed (no CourtReserve member by that name).", out["message"])

    def test_the_courts_own_lineup_wins_over_the_session_list(self):
        self.rosters.return_value = [{"date": "2026-12-20", "courts": [
            {"court": "5C", "players": [row("Cy Park")]},
            {"court": "7A", "players": [row("Nick Kuek"), row("Bo Chen"), row("Flo Kim"), {"name": "Bo's guest", "crName": ""}]},
        ]}]
        out = self.handoff()
        self.assertEqual(self.cr.saves[0], ("edit", ["Flo Kim"]))
        self.assertIn("Not added: Bo's guest (guest without a name).", out["message"])
        self.players.assert_not_called()

    def test_a_retry_skips_players_already_on_and_takes_the_new_holder_off_first(self):
        self.cr.players = ["Nick Kuek", "Ann Lee", "Bo Chen", "Placeholder #1", "Placeholder #2"]
        out = self.handoff()
        self.assertEqual(self.cr.saves, [("edit", ["Cy Park"]), ("swap", "Bo Chen")])
        self.assertEqual(self.cr.players.count("Bo Chen"), 1)
        self.assertIn("Added to the reservation: Cy Park.", out["message"])

    def test_a_full_foursome_can_be_handed_to_one_of_its_players(self):
        self.cr.players = ["Nick Kuek", "Ann Lee", "Bo Chen", "Cy Park"]
        out = self.handoff()
        self.assertTrue(out["ok"], out["message"])
        self.assertEqual(self.cr.saves, [("edit", ["Placeholder"]), ("swap", "Bo Chen")])
        self.assertEqual(sorted(self.cr.players), ["Ann Lee", "Bo Chen", "Cy Park", "Placeholder"])
        self.assertNotIn("Added to the reservation", out["message"])

    def test_players_past_the_court_limit_are_left_off_in_sign_up_order(self):
        self.players.return_value = [row(n) for n in NAMES]
        out = self.handoff()
        self.assertEqual(len(self.cr.players), cr_roster.MAX_PLAYERS)
        self.assertTrue(out["ok"])
        self.assertIn("Left off because the reservation is full: Gus Ray.", out["message"])

    def test_a_refusal_as_full_leaves_the_last_player_off(self):
        self.players.return_value = [row(n) for n in NAMES[:6]]
        self.cr.full_at = 4
        with self.assertLogs("utils.cr_roster", "WARNING"):
            out = self.handoff()
        self.assertEqual(self.cr.saves, [("edit", ["Ann Lee", "Cy Park", "Di Fox"]), ("swap", "Bo Chen")])
        self.assertIn("full: Ed Orr.", out["message"])

    def assert_stopped(self, out, on_reservation):
        self.assertEqual((out["ok"], out["status"], out["stillMine"]), (False, "error", True))
        self.assertNotIn("swap", [kind for kind, _ in self.cr.saves])
        self.assertEqual(self.cr.players, on_reservation)
        self.hand_off.assert_not_called()

    def test_a_refused_add_keeps_the_booker_as_holder(self):
        before = list(self.cr.players)
        for error in (cr_roster.Rejected("Edit", 0, "Cy Park not allowed on this reservation"), RuntimeError("Edit saved nothing within 30s")):
            with self.subTest(error=str(error)):
                self.store_alerts.reset_mock()
                self.cr.edit_error = error
                with self.assertLogs("utils.cr_roster", "ERROR"):
                    out = self.handoff()
                self.assert_stopped(out, before)
                self.assertIn(str(error), out["message"].splitlines()[0])

    def test_an_add_that_did_not_save_stops_and_names_who_was_added(self):
        self.cr.drops = {"Cy Park"}
        with self.assertLogs("utils.cr_roster", "ERROR"):
            out = self.handoff()
        self.assert_stopped(out, self.cr.players)
        self.assertIn("Cy Park did not save on the reservation", out["message"])
        self.assertIn("Added to the reservation: Ann Lee.", out["message"])

    def test_a_failed_swap_keeps_the_booker_and_names_who_was_added(self):
        self.cr.swap_error = RuntimeError("Swap rejected\nstack")
        with self.assertLogs("utils.cr_roster", "ERROR"):
            out = self.handoff()
        self.assertEqual((out["ok"], out["stillMine"]), (False, True))
        self.assertIn("Added to the reservation: Ann Lee, Cy Park.", out["message"].splitlines()[0])

    def test_a_swap_that_landed_before_its_error_is_not_still_mine(self):
        real_swap = self.cr.swap

        def landed(*args):
            real_swap(*args)
            raise RuntimeError("connection lost")

        with mock.patch.object(cr_roster, "swap", landed), self.assertLogs("utils.cr_roster", "ERROR"):
            out = self.handoff()
        self.assertEqual((out["ok"], out["stillMine"]), (False, False))
        self.assertIn("may have left your account", out["message"])

    def test_unreadable_players_stop_before_any_change(self):
        self.cr.players = []
        with self.assertRaisesRegex(RuntimeError, "Could not read the players"):
            asyncio.run(self.cr.run_jobs([{"date": "2026-12-20", "court": "7A", "to": "Bo Chen"}]))
        self.assertEqual(self.cr.saves, [])

    def test_an_unread_sign_up_list_stops_before_the_job(self):
        self.players.side_effect = RuntimeError("down")
        with self.assertLogs("utils.prompt_store", "WARNING"):
            out = self.handoff()
        self.run_jobs.assert_not_awaited()
        self.assertEqual((out["ok"], out["stillMine"]), (False, True))
        self.assertIn("couldn't read the sign-up list (down)", out["message"])

    def test_a_court_with_no_session_is_handed_over_with_no_adds(self):
        self.players.side_effect = urllib.error.HTTPError("u", 404, "Not Found", {}, io.BytesIO(b"{}"))
        self.assertTrue(self.handoff()["ok"])
        self.assertEqual(self.cr.saves, [("swap", "Bo Chen")])


class PromptTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.ps.record_prompt(DAY, COURT)
        self.cr = FakeCourtReserve()
        self.cr.install(self)
        self.run_jobs.side_effect = self.cr.run_jobs
        self.players.return_value = SIGNUPS

    def test_a_prompt_hand_off_saves_the_others_first(self):
        # The app's prompt picker sends the sign-up name, not the CourtReserve name.
        self.run_actions("cant_play", ("handoff", "Bo"))
        self.assertEqual(self.cr.saves, [("edit", ["Ann Lee", "Cy Park"]), ("swap", "Bo Chen")])
        self.assertEqual(self.stored(PID)["answer"], "handed_off")
        self.assertIn("Not added: Zed", self.alert.call_args.args[2])

    def test_a_failed_add_returns_the_prompt_to_its_menu(self):
        self.cr.edit_error = RuntimeError("refused")
        with self.assertLogs("utils.cr_roster", "ERROR"):
            self.run_actions("cant_play", ("handoff", "Bo"))
        self.assertEqual(self.cr.saves, [])
        self.assertEqual((self.stored()["stage"], self.stored()["answer"]), ("cant_play_menu", None))
