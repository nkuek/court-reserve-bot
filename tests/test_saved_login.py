"""saved_login.py and the key behind it, against a temp users.db."""

import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet

from utils import user_store

USER, OTHER = 4242, 5151
EMAIL, PASSWORD = "me@example.com", "hunter2-secret"


class StoreEnvCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = {"ENCRYPTION_KEY": Fernet.generate_key().decode(), "ADMIN_USER_IDS": str(USER)}
        for p in (
            mock.patch.object(user_store, "_get_db_path", return_value=Path(tmp.name) / "users.db"),
            mock.patch.dict(os.environ, self.env, clear=True),
        ):
            p.start()
            self.addCleanup(p.stop)

    def save_under_another_key(self, uid):
        with mock.patch.dict(os.environ, {"ENCRYPTION_KEY": Fernet.generate_key().decode()}):
            user_store.save_user_credentials(uid, "old@example.com", "old")


class KeyTest(StoreEnvCase):
    def test_without_a_key_nothing_is_saved_or_read_even_with_a_discord_token(self):
        self.assertTrue(hasattr(user_store, "MissingEncryptionKey"), "user_store.MissingEncryptionKey is missing")
        user_store.save_user_credentials(USER, EMAIL, PASSWORD)
        with mock.patch.dict(os.environ, {"ENCRYPTION_KEY": "", "DISCORD_BOT_TOKEN": "a-token"}):
            with self.assertRaisesRegex(user_store.MissingEncryptionKey, "ENCRYPTION_KEY is not set"):
                user_store.save_user_credentials(USER, "x@example.com", "x")
            with self.assertRaises(user_store.MissingEncryptionKey):
                user_store.get_user_credentials(USER)
        self.assertEqual(user_store.get_user_credentials(USER), (EMAIL, PASSWORD))


class SavedLoginTest(StoreEnvCase):
    def setUp(self):
        super().setUp()
        self.assertIsNotNone(importlib.util.find_spec("saved_login"), "saved_login.py is missing")
        import saved_login

        self.sl = saved_login
        p = mock.patch.object(saved_login, "load_dotenv")
        p.start()
        self.addCleanup(p.stop)

    def run_command(self, command, stdin="", tty_answers=None):
        """Run the command and return its exit code and everything it printed."""
        source = io.StringIO(stdin)
        source.isatty = lambda: tty_answers is not None
        email, *passwords = tty_answers or [""]
        out = io.StringIO()
        with mock.patch("sys.argv", ["saved_login.py", command]), mock.patch("sys.stdin", source), \
             mock.patch("builtins.input", return_value=email), mock.patch("getpass.getpass", side_effect=passwords), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = self.sl.main()
        for secret in (EMAIL, PASSWORD, "new-secret", self.env["ENCRYPTION_KEY"]):
            self.assertNotIn(secret, out.getvalue())
        return code, out.getvalue()

    def test_set_saves_two_piped_lines_and_check_reads_them(self):
        code, out = self.run_command("set", f"{EMAIL}\n{PASSWORD}\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(user_store.get_user_credentials(USER), (EMAIL, PASSWORD))
        code, out = self.run_command("check")
        self.assertEqual(code, 0)
        self.assertIn("1 saved login(s), 1 readable", out)

    def test_an_empty_email_keeps_the_saved_one(self):
        user_store.save_user_credentials(USER, EMAIL, PASSWORD)
        for name, kwargs in [("piped", {"stdin": "\nnew-secret\n"}), ("typed", {"tty_answers": ["", "new-secret", "new-secret"]})]:
            with self.subTest(name):
                user_store.save_user_credentials(USER, EMAIL, PASSWORD)
                self.assertEqual(self.run_command("set", **kwargs)[0], 0)
                self.assertEqual(user_store.get_user_credentials(USER), (EMAIL, "new-secret"))

    def test_bad_input_saves_nothing(self):
        user_store.save_user_credentials(USER, EMAIL, PASSWORD)
        for name, kwargs, reason in [
            ("one line", {"stdin": "new-secret\n"}, "two lines"),
            ("empty password", {"stdin": f"{EMAIL}\n\n"}, "password is empty"),
            ("typo", {"tty_answers": [EMAIL, "new-secret", "new-secert"]}, "differ"),
        ]:
            with self.subTest(name):
                code, out = self.run_command("set", **kwargs)
                self.assertEqual(code, 1)
                self.assertIn(reason, out)
                self.assertEqual(user_store.get_user_credentials(USER), (EMAIL, PASSWORD))

    def test_an_empty_email_with_no_readable_login_asks_for_it(self):
        self.save_under_another_key(USER)
        code, out = self.run_command("set", "\nnew-secret\n")
        self.assertEqual(code, 1)
        self.assertIn("enter the email too", out)

    def test_check_fails_only_when_the_login_bookings_use_cannot_be_read(self):
        user_store.save_user_credentials(USER, EMAIL, PASSWORD)
        self.save_under_another_key(OTHER)
        code, out = self.run_command("check")
        self.assertEqual(code, 0)
        self.assertIn("2 saved login(s), 1 readable", out)
        self.save_under_another_key(USER)
        code, out = self.run_command("check")
        self.assertEqual(code, 1)
        self.assertIn("NOT READABLE", out)

    def test_no_single_user_saves_nothing(self):
        with mock.patch.dict(os.environ, {"ADMIN_USER_IDS": "1,2"}):
            code, out = self.run_command("set", f"{EMAIL}\n{PASSWORD}\n")
        self.assertEqual(code, 1)
        self.assertIn("ADMIN_USER_IDS", out)
        self.assertEqual(user_store.saved_login_ids(), [])


if __name__ == "__main__":
    unittest.main()
