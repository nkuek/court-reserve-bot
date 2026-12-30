"""scripts/migrate_encryption_key.py against a temp checkout. The real one touches the only copy of a login."""

import base64
import contextlib
import hashlib
import importlib.util
import io
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet
from dotenv import dotenv_values

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "migrate_encryption_key.py"
# As long as real ids, so neither can turn up in a printed backup time.
USER, OTHER = 100000000000004242, 100000000000005151
TOKEN = "discord-token-secret"
LOGINS = {USER: ("me@example.com", "hunter2-secret"), OTHER: ("other@example.com", "other-secret")}


def key_from(token: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest()))


class MigrateCase(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SCRIPT.exists(), "scripts/migrate_encryption_key.py is missing")
        spec = importlib.util.spec_from_file_location("migrate_encryption_key", SCRIPT)
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        (self.repo / "data").mkdir()
        (self.repo / "bot.py").write_text("# no chat client\n")
        self.env = self.repo / ".env"
        self.env.write_text(f"EMAIL=roster@example.com\nDISCORD_BOT_TOKEN={TOKEN}\nADMIN_USER_IDS={USER}\nHEADLESS=true")
        self.env.chmod(0o600)
        with self.db() as con:
            con.execute("CREATE TABLE users (discord_id INTEGER PRIMARY KEY, email_encrypted TEXT, password_encrypted TEXT)")
            con.execute("CREATE TABLE schedules (id INTEGER PRIMARY KEY, discord_id INTEGER)")
            con.executemany("INSERT INTO schedules VALUES (?, ?)", [(i, USER) for i in (37, 38, 40, 47)])
        for uid in LOGINS:
            self.save(uid, key_from(TOKEN))

    @contextlib.contextmanager
    def db(self):
        con = sqlite3.connect(self.repo / "data" / "users.db")
        try:
            with con:
                yield con
        finally:
            con.close()

    def save(self, uid, fernet):
        email, password = (fernet.encrypt(v.encode()).decode() for v in LOGINS[uid])
        with self.db() as con:
            con.execute("INSERT OR REPLACE INTO users VALUES (?, ?, ?)", (uid, email, password))

    def rows(self):
        with self.db() as con:
            return con.execute("SELECT * FROM users ORDER BY discord_id").fetchall()

    def run_script(self, command, blockers=()):
        out = io.StringIO()
        with mock.patch.object(self.m, "blockers", return_value=list(blockers)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = self.m.main([command, "--repo", str(self.repo)])
        self.assert_no_secret(out.getvalue())
        return code, out.getvalue()

    def assert_no_secret(self, text):
        secrets = [TOKEN, dotenv_values(self.env).get("ENCRYPTION_KEY"), str(USER), str(OTHER), *(v for login in LOGINS.values() for v in login)]
        for secret in filter(None, secrets):
            self.assertNotIn(secret, text)

    def new_key(self) -> Fernet:
        return Fernet(dotenv_values(self.env)["ENCRYPTION_KEY"].encode())

    def assert_unchanged(self, before):
        self.assertEqual((self.env.read_text(), self.rows()), before)

    def state(self):
        return self.env.read_text(), self.rows()


class MigrateTest(MigrateCase):
    def test_migrate_re_encrypts_every_login_and_keeps_a_backup_of_both_files(self):
        env_before, rows_before = self.state()
        code, out = self.run_script("migrate")
        self.assertEqual(code, 0, out)
        key = self.new_key()
        self.assertEqual({uid: tuple(key.decrypt(v.encode()).decode() for v in login) for uid, *login in self.rows()}, LOGINS)
        self.assertEqual(self.env.read_text().splitlines()[:4], env_before.splitlines())
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o600)
        with self.db() as con:
            self.assertEqual(con.execute("SELECT id, discord_id FROM schedules ORDER BY id").fetchall(), [(i, USER) for i in (37, 38, 40, 47)])

        [db_copy] = (self.repo / "data" / "backups").iterdir()
        [env_copy] = self.repo.glob(".env.bak-*")
        with contextlib.closing(sqlite3.connect(db_copy)) as con:
            self.assertEqual(con.execute("SELECT * FROM users ORDER BY discord_id").fetchall(), rows_before)
        self.assertEqual(env_copy.read_text(), env_before)
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in (db_copy, env_copy)}, {0o600})

        after = self.state()
        code, out = self.run_script("migrate")
        self.assertEqual(code, 0)
        self.assertIn("Already done", out)
        self.assert_unchanged(after)

    def test_a_blank_key_line_is_replaced(self):
        self.env.write_text("ENCRYPTION_KEY=\n" + self.env.read_text())
        self.assertEqual(self.run_script("migrate")[0], 0)
        self.assertEqual(self.env.read_text().count("ENCRYPTION_KEY"), 1)
        self.new_key().decrypt(self.rows()[0][1].encode())

    def test_a_login_no_booking_uses_and_the_old_key_cannot_open_is_left_alone(self):
        self.save(OTHER, Fernet(Fernet.generate_key()))
        left = self.rows()[1]
        code, out = self.run_script("migrate")
        self.assertEqual(code, 0, out)
        self.assertIn("Left 1 login(s) as they were", out)
        self.assertEqual(self.rows()[1], left)
        self.new_key().decrypt(self.rows()[0][1].encode())

    def test_it_changes_nothing_when_a_login_bookings_use_does_not_open(self):
        self.save(USER, Fernet(Fernet.generate_key()))
        before = self.state()
        code, out = self.run_script("migrate")
        self.assertEqual(code, 1)
        self.assertIn("Nothing was changed", out)
        self.assert_unchanged(before)
        self.assertEqual(list(self.repo.glob(".env.bak-*")), [])

    def test_a_run_killed_before_its_commit_is_finished_by_the_next_run(self):
        # The kill leaves the new key in .env beside rows the old key still opens.
        self.env.write_text(self.env.read_text() + f"\nENCRYPTION_KEY={Fernet.generate_key().decode()}\n")
        code, out = self.run_script("migrate")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.env.read_text().count("ENCRYPTION_KEY"), 1)
        self.assertEqual(self.m.opened(self.rows(), self.new_key()), LOGINS)

    def test_a_key_that_opens_only_a_login_no_booking_uses_stops_it(self):
        key = Fernet.generate_key()
        self.env.write_text(self.env.read_text() + f"\nENCRYPTION_KEY={key.decode()}\n")
        self.save(OTHER, Fernet(key))
        before = self.state()
        code, out = self.run_script("migrate")
        self.assertEqual(code, 1)
        self.assertIn("not every one", out)
        self.assert_unchanged(before)

    def test_a_failure_partway_restores_both_files(self):
        before = self.state()
        opened, new_fernet = self.m.opened, self.m.new_fernet

        def broken_once_written(env):
            if env.get("ENCRYPTION_KEY"):
                raise OSError("disk")
            return new_fernet(env)

        for name, patch in [
            ("after the .env write", mock.patch.object(self.m, "new_fernet", broken_once_written)),
            # The old rows open, and the re-encrypted ones do not.
            ("before the commit", mock.patch.object(self.m, "opened", lambda rows, key: opened(rows, key) if rows == before[1] else {})),
        ]:
            with self.subTest(name), patch:
                try:
                    code, _ = self.run_script("migrate")
                except OSError:
                    code = 1
                self.assertEqual(code, 1)
                self.assert_unchanged(before)
                self.assertTrue(list(self.repo.glob(".env.bak-*")))

    def test_an_interrupt_right_after_the_commit_keeps_the_new_key(self):
        class InterruptedAfterCommit(sqlite3.Connection):
            def execute(self, sql, *args):
                result = super().execute(sql, *args)
                if sql == "COMMIT":
                    raise KeyboardInterrupt
                return result

        connect = sqlite3.connect
        with mock.patch.object(self.m.sqlite3, "connect", lambda path, **kw: connect(path, factory=InterruptedAfterCommit, **kw)),              self.assertRaises(KeyboardInterrupt):
            self.run_script("migrate")
        # The new key is the only one that opens these rows.
        self.assertEqual(self.m.opened(self.rows(), self.new_key()), LOGINS)

    def test_a_login_only_a_schedule_uses_must_open_too(self):
        with self.db() as con:
            con.execute("INSERT INTO schedules VALUES (50, ?)", (OTHER,))
        self.save(OTHER, Fernet(Fernet.generate_key()))
        before = self.state()
        code, out = self.run_script("migrate")
        self.assertEqual(code, 1)
        self.assertIn("does not open every login that bookings use", out)
        self.assert_unchanged(before)

    def test_a_login_saved_during_the_backup_stops_it(self):
        back_up_env = self.m.back_up_env

        def save_meanwhile(*args):
            self.save(OTHER, key_from(TOKEN))
            return back_up_env(*args)

        env = self.env.read_text()
        with mock.patch.object(self.m, "back_up_env", save_meanwhile):
            code, out = self.run_script("migrate")
        self.assertEqual(code, 1)
        self.assertIn("changed during the backup", out)
        self.assertEqual(self.env.read_text(), env)
        self.assertEqual(self.m.opened(self.rows(), key_from(TOKEN)), LOGINS)

    def test_a_running_bot_or_the_booking_window_stops_it(self):
        before = self.state()
        code, out = self.run_script("migrate", blockers=["bot.py is running."])
        self.assertEqual(code, 1)
        self.assertIn("bot.py is running", out)
        self.assert_unchanged(before)

    def test_blockers_names_the_running_scripts_and_the_window(self):
        ps = "/opt/x/Python.app/Contents/MacOS/Python bot.py\n/r/.venv/bin/python /r/court_booking.py --time 21:00\nvim bot.py\ntmux new-session cd /r && .venv/bin/python bot.py\n"
        for hour, minute, commands, want in [
            (19, 39, "vim bot.py\n", []),
            (19, 40, "", ["19:40"]),
            (20, 14, "", ["19:40"]),
            (20, 15, "", []),
            (20, 39, "", []),
            (20, 40, "", ["20:40"]),
            (21, 14, "", ["20:40"]),
            (21, 15, "", []),
            (12, 0, ps, ["bot.py, court_booking.py is running"]),
        ]:
            with self.subTest(hour=hour, minute=minute), mock.patch.object(self.m, "datetime") as clock, \
                 mock.patch.object(self.m.subprocess, "run", return_value=mock.Mock(stdout=commands)):
                clock.now.return_value = datetime(2026, 12, 24, hour, minute)
                got = self.m.blockers()
                self.assertEqual(len(got), len(want), got)
                for text, part in zip(got, want):
                    self.assertIn(part, text)


class CheckTest(MigrateCase):
    def test_check_piped_over_stdin_counts_what_each_key_opens_and_changes_nothing(self):
        before = self.state()
        with SCRIPT.open() as source:
            r = subprocess.run([sys.executable, "-", "check"], cwd=self.repo, stdin=source, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("The key from DISCORD_BOT_TOKEN: opens 2 of 2, and 1 of the 1 that bookings use.", r.stdout)
        self.assertIn("ENCRYPTION_KEY: not set.", r.stdout)
        self.assert_no_secret(r.stdout + r.stderr)
        self.assert_unchanged(before)

    def test_check_fails_when_no_key_opens_the_login_bookings_use(self):
        self.save(USER, Fernet(Fernet.generate_key()))
        self.assertEqual(self.run_script("check")[0], 1)

    def test_a_folder_that_is_not_the_checkout_stops_it(self):
        (self.repo / "bot.py").unlink()
        code, out = self.run_script("check")
        self.assertEqual(code, 1)
        self.assertIn("bot.py is not in", out)

    def test_two_possible_api_users_stop_it(self):
        self.env.write_text(self.env.read_text().replace(f"IDS={USER}", f"IDS={USER},{OTHER}"))
        code, out = self.run_script("migrate")
        self.assertEqual(code, 1)
        self.assertIn("must name one user", out)


class DropTokenTest(MigrateCase):
    def test_the_token_stays_until_the_new_key_opens_every_login(self):
        for name, setup in [
            ("nothing migrated", lambda: None),
            # A login only the token opens would be lost with it, even one no booking uses.
            ("another user's login left behind", lambda: (self.run_script("migrate"), self.save(OTHER, key_from(TOKEN)))),
        ]:
            with self.subTest(name):
                setup()
                before = self.state()
                code, out = self.run_script("drop-token")
                self.assertEqual(code, 1)
                self.assertIn("the token stays", out)
                self.assert_unchanged(before)

    def test_the_token_stays_while_bot_py_still_needs_it(self):
        self.run_script("migrate")
        (self.repo / "bot.py").write_text('TOKEN = os.environ["DISCORD_BOT_TOKEN"]\n')
        before = self.state()
        code, out = self.run_script("drop-token")
        self.assertEqual(code, 1)
        self.assertIn("Deploy the version without Discord first", out)
        self.assert_unchanged(before)

    def test_it_removes_only_the_token_line_and_a_repeat_does_nothing(self):
        self.run_script("migrate")
        old = self.env.read_text()
        code, out = self.run_script("drop-token")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.env.read_text(), old.replace(f"DISCORD_BOT_TOKEN={TOKEN}\n", ""))
        self.assertIn(old, [p.read_text() for p in self.repo.glob(".env.bak-*")])
        code, out = self.run_script("drop-token")
        self.assertEqual(code, 0)
        self.assertIn("Already done", out)


if __name__ == "__main__":
    unittest.main()
