import asyncio
import importlib.util
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from tests import clock  # noqa: F401 -- imported for its side effect, which stubs Playwright where it is not installed

DAY, COURT, PID = "2026-12-20", "5C", "2026-12-20-5C"
TODAY = datetime(2026, 12, 16, 10, 0)
PLAYERS = [
    {"name": "Nick", "crName": "Nick Kuek"},
    {"name": "Ann", "crName": "Ann Lee", "waitlisted": False},
    {"name": "Annie", "crName": "Ann Lee"},
    {"name": "Bo", "crName": "Bo Chen", "waitlisted": True},
    {"name": "Cy", "crName": "Cy Park"},
]


class StoreCase(unittest.TestCase):
    """Points the store at a temp file and mocks the sign-up app, run_jobs, alerts, the quiet window, and today."""

    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("utils.prompt_store"), "utils/prompt_store.py is missing")
        from constants import LOCAL_TZ
        from utils import prompt_store, roster_loop, signup_app

        self.ps = prompt_store
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "data" / "booker_prompts.json"
        self.today = TODAY.replace(tzinfo=LOCAL_TZ)
        self.set_booker = mock.Mock()
        self.players = mock.Mock(return_value=PLAYERS)
        self.rosters = mock.Mock(return_value=[])
        self.remove_court = mock.Mock()
        self.hand_off = mock.Mock()
        self.run_jobs = mock.AsyncMock(return_value=[{"status": "cancelled"}])
        self.alert = mock.Mock(return_value="id")
        self.quiet = mock.Mock(return_value=False)
        self.now = mock.Mock(return_value=self.today)
        for p in (
            mock.patch.object(prompt_store, "STORE_PATH", self.path),
            mock.patch.object(prompt_store, "send_alert", self.alert),
            mock.patch.object(prompt_store, "_quiet_now", self.quiet),
            mock.patch.object(prompt_store, "now_eastern", self.now),
            mock.patch.object(signup_app, "set_booker_playing", self.set_booker),
            mock.patch.object(signup_app, "players", self.players),
            mock.patch.object(signup_app, "rosters", self.rosters),
            mock.patch.object(signup_app, "remove_court", self.remove_court),
            mock.patch.object(signup_app, "hand_off_court", self.hand_off),
            mock.patch.object(roster_loop, "run_jobs", self.run_jobs),
            # Configured, so a hand-off that goes through updates the (faked) sign-up app.
            mock.patch.dict(os.environ, {"SIGNUP_APP_URL": "https://signup.example", "SIGNUP_BOT_TOKEN": "t", "SIGNUP_BOOKER_NAME": "Nick"}),
        ):
            p.start()
            self.addCleanup(p.stop)
        prompt_store._reset_for_tests()
        self.addCleanup(prompt_store._reset_for_tests)

    def stored(self, pid=PID):
        return json.loads(self.path.read_text())["prompts"].get(pid)

    def run_actions(self, *steps):
        """Apply each (action, player) step in order on one loop, then wait for jobs. Returns each reply."""

        async def go():
            out = []
            for step in steps:
                action, player = step if isinstance(step, tuple) else (step, None)
                out.append(await self.ps.apply_action(PID, action, player))
            await self.ps.wait_idle()
            return out

        return asyncio.run(go())

    def error_of(self, *steps):
        """The PromptError the last step raises, after the earlier steps succeed."""
        *before, last = steps
        self.run_actions(*before)
        with self.assertRaises(self.ps.PromptError) as cm:
            self.run_actions(last)
        return cm.exception
