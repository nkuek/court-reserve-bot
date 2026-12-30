#!/usr/bin/env python3
"""Saves or checks the CourtReserve login that bookings use. Run it on the bot Mac.

Usage:
    python saved_login.py set      ask for the email and password, and save them
    python saved_login.py check    say whether each saved login can be read

Without a terminal, set reads two lines from stdin: the email, then the password. An empty email keeps the
saved one. The next booking uses the new login, with no restart. It never prints a login.
"""

import argparse
import getpass
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from utils.api.server import admin_ids_from_env, resolve_discord_id
from utils.user_store import get_user_credentials, save_user_credentials, saved_login_ids


def _readable(user_id: int) -> bool:
    try:
        return get_user_credentials(user_id) is not None
    except Exception:
        return False


def _ask() -> tuple[str, str]:
    if not sys.stdin.isatty():
        lines = sys.stdin.read().splitlines()
        if len(lines) != 2:
            raise ValueError("Expected two lines on stdin: the email, which may be empty, then the password.")
        return lines[0].strip(), lines[1]
    email = input("CourtReserve email (Enter keeps the saved one): ").strip()
    password = getpass.getpass("CourtReserve password: ")
    if getpass.getpass("Same password again: ") != password:
        raise ValueError("The two passwords differ.")
    return email, password


def set_login(user_id: int) -> None:
    email, password = _ask()
    if not password:
        raise ValueError("The password is empty.")
    if not email:
        if not _readable(user_id):
            raise ValueError("No saved email can be read, so enter the email too.")
        email, _ = get_user_credentials(user_id)
    save_user_credentials(user_id, email, password)
    if get_user_credentials(user_id) != (email, password):
        raise RuntimeError("The saved login did not read back the same.")
    print("Saved the login, and it reads back the same. The next booking uses it.")
    print("Roster sync, cancels, and hand-offs sign in with EMAIL and PASSWORD in .env.")
    print("If they are the same account, change those too, then restart the bot outside 19:40 to 20:15 and 20:40 to 21:15 Eastern.")


def check_logins(user_id: int) -> bool:
    ids = saved_login_ids()
    readable = sum(_readable(uid) for uid in ids)
    ok = _readable(user_id)
    print(f"{len(ids)} saved login(s), {readable} readable.")
    print(f"The login that bookings use: {'readable' if ok else 'NOT READABLE'}.")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Save or check the CourtReserve login that bookings use.")
    parser.add_argument("command", choices=("set", "check"))
    command = parser.parse_args().command
    load_dotenv(Path(__file__).parent / ".env")
    user_id, why = resolve_discord_id(dict(os.environ), admin_ids_from_env(os.environ))
    if user_id is None:
        print(f"No user to save the login for: {why}", file=sys.stderr)
        return 1
    try:
        if command == "check":
            return 0 if check_logins(user_id) else 1
        set_login(user_id)
        return 0
    except (ValueError, RuntimeError) as e:
        print(f"Nothing saved: {e}" if isinstance(e, ValueError) else str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
