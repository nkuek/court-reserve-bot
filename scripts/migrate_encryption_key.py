#!/usr/bin/env python3
"""Moves the saved CourtReserve logins to an ENCRYPTION_KEY, so the bot does not need DISCORD_BOT_TOKEN to open them.

It works on the checkout on the bot Mac. Pipe it in, because an extra file there stops autodeploy:
    scripts/remote.sh exec '.venv/bin/python - check' < scripts/migrate_encryption_key.py

Commands:
    check       say which key opens the logins and what stands in the way, and change nothing
    migrate     back up users.db and .env, add an ENCRYPTION_KEY to .env, and re-encrypt the logins
    drop-token  remove DISCORD_BOT_TOKEN from .env, once ENCRYPTION_KEY opens the logins

It prints counts and file names only, never a login, a key, or a token.
"""

import argparse
import base64
import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
from dotenv import dotenv_values

# The nightly bookings and their 9 PM tries run in these windows, so the bot must stay up.
QUIET_WINDOWS = (((19, 40), (20, 15)), ((20, 40), (21, 15)))
# Matched at the start of a command line, because the tmux server repeats its first session's command in its own.
RUNNING = re.compile(r"(?:[^ ]*/)?(?:python[0-9.]*|uv) (?:run )?(?:[^ ]*/)?((?:bot|court_booking|roster_sync)\.py)", re.IGNORECASE)


class Stop(Exception):
    """A reason to change nothing more, worded for Nick."""


def blockers() -> list[str]:
    """What makes a migration unsafe right now."""
    out = []
    now = datetime.now(ZoneInfo("America/New_York"))
    for (h1, m1), (h2, m2) in QUIET_WINDOWS:
        if (h1, m1) <= (now.hour, now.minute) < (h2, m2):
            out.append(f"It is between {h1}:{m1} and {h2}:{m2} Eastern, when the nightly bookings run.")
    commands = subprocess.run(["ps", "-Ao", "command"], capture_output=True, text=True, check=True).stdout.splitlines()
    names = sorted({m.group(1) for m in map(RUNNING.match, commands) if m})
    if names:
        # A running bot keeps its old key in memory and could not open a re-encrypted login.
        out.append(f"{', '.join(names)} is running. Stop the bot and let any booking finish first.")
    return out


def token_fernet(env: dict) -> Fernet | None:
    """The key the bot derives from its Discord token when ENCRYPTION_KEY is not set."""
    token = env.get("DISCORD_BOT_TOKEN")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest())) if token else None


def new_fernet(env: dict) -> Fernet | None:
    key = env.get("ENCRYPTION_KEY")
    return Fernet(key.encode()) if key else None


def opened(rows: list[tuple], fernet: Fernet | None) -> dict[int, tuple[str, str]]:
    """The logins this key opens, by user id."""
    out = {}
    for uid, email, password in rows if fernet else ():
        try:
            out[uid] = (fernet.decrypt(email.encode()).decode(), fernet.decrypt(password.encode()).decode())
        except InvalidToken:
            pass
    return out


def read_rows(con: sqlite3.Connection) -> list[tuple]:
    return con.execute("SELECT discord_id, email_encrypted, password_encrypted FROM users").fetchall()


def needed_ids(con: sqlite3.Connection, env: dict) -> set[int]:
    """Users whose login bookings use: the API's user and every schedule's owner."""
    ids = set()
    if con.execute("SELECT 1 FROM sqlite_master WHERE name = 'schedules'").fetchone():
        ids = {row[0] for row in con.execute("SELECT DISTINCT discord_id FROM schedules")}
    api_user = {int(raw) for raw in re.findall(r"\d+", env.get("COURTBOT_API_DISCORD_ID") or env.get("ADMIN_USER_IDS") or "")}
    if len(api_user) != 1:
        raise Stop("COURTBOT_API_DISCORD_ID or ADMIN_USER_IDS must name one user, so the API's login can be checked.")
    return ids | api_user


def write_env(path: Path, text: str) -> None:
    """Replace .env in one step, so a crash leaves the old file or the new one."""
    tmp = path.with_name(".env.bak-tmp")  # A name git ignores.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    shutil.copymode(path, tmp)
    os.replace(tmp, path)


def without(text: str, name: str) -> str:
    """The .env text with every line that sets name left out."""
    return re.sub(rf"^[ \t]*(export[ \t]+)?{name}[ \t]*=.*(\n|\Z)", "", text, flags=re.MULTILINE)


def back_up_env(env_path: Path, stamp: str) -> Path:
    copy = env_path.with_name(f".env.bak-{stamp}")
    shutil.copyfile(env_path, copy)
    copy.chmod(0o600)
    return copy


def back_up_db(con: sqlite3.Connection, repo: Path, stamp: str, rows: list[tuple]) -> Path:
    folder = repo / "data" / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / f"users-{stamp}.db"
    copy = sqlite3.connect(path)
    try:
        path.chmod(0o600)
        con.backup(copy)
        if read_rows(copy) != rows:
            raise Stop("The backup of users.db does not match it, so nothing was changed.")
    finally:
        copy.close()
    return path


def migrate(repo: Path, env_path: Path, stamp: str) -> None:
    stops = blockers()
    if stops:
        raise Stop(" ".join(stops))
    env = dotenv_values(env_path)
    con = sqlite3.connect(repo / "data" / "users.db", isolation_level=None)
    try:
        rows = read_rows(con)
        needed = needed_ids(con, env)
        with_new_key = opened(rows, new_fernet(env)).keys()
        if needed <= with_new_key:
            print("Already done: ENCRYPTION_KEY is set and opens the logins that bookings use.")
            return
        if with_new_key:
            raise Stop("ENCRYPTION_KEY is set and opens a login, but not every one that bookings use. Nothing was changed.")
        # A key that opens nothing comes from a run killed between the .env write and the commit, so it is replaced.
        logins = opened(rows, token_fernet(env))
        if not needed <= logins.keys():
            raise Stop("The key from DISCORD_BOT_TOKEN does not open every login that bookings use. Nothing was changed.")

        db_copy, env_copy = back_up_db(con, repo, stamp, rows), back_up_env(env_path, stamp)
        print(f"Backed up to {db_copy.relative_to(repo)} and {env_copy.name}.")

        # .env takes the key before the rows commit. The other order could lose the only key to committed rows.
        old_text = env_path.read_text()
        kept = without(old_text, "ENCRYPTION_KEY")
        con.execute("BEGIN IMMEDIATE")
        try:
            if read_rows(con) != rows:
                raise Stop("users.db changed during the backup. Nothing was changed. Run it again.")
            write_env(env_path, kept + ("" if kept.endswith("\n") or not kept else "\n") + f"ENCRYPTION_KEY={Fernet.generate_key().decode()}\n")
            fernet = new_fernet(dotenv_values(env_path))
            for uid, (email, password) in logins.items():
                con.execute(
                    "UPDATE users SET email_encrypted = ?, password_encrypted = ? WHERE discord_id = ?",
                    (fernet.encrypt(email.encode()).decode(), fernet.encrypt(password.encode()).decode(), uid),
                )
            if opened(read_rows(con), fernet) != logins:
                raise Stop("A re-encrypted login did not read back the same. Nothing was changed.")
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            # Rows that did commit need the new key, so .env goes back only beside the old rows.
            if read_rows(con) == rows:
                write_env(env_path, old_text)
            raise
    finally:
        con.close()

    # Read again from disk, as the bot will at its next start.
    con = sqlite3.connect(repo / "data" / "users.db")
    try:
        if opened(read_rows(con), new_fernet(dotenv_values(env_path))) != logins:
            raise Stop(f"The logins on disk do not open with the new key. Restore {db_copy.relative_to(repo)} and {env_copy.name}.")
    finally:
        con.close()
    print(f"Re-encrypted {len(logins)} login(s) with a new ENCRYPTION_KEY, and each one reads back the same.")
    if len(rows) > len(logins):
        print(f"Left {len(rows) - len(logins)} login(s) as they were: the old key does not open them, and no booking uses them.")


def check(repo: Path, env_path: Path) -> bool:
    env = dotenv_values(env_path)
    con = sqlite3.connect(f"{(repo / 'data' / 'users.db').as_uri()}?mode=ro", uri=True)
    try:
        rows, needed = read_rows(con), needed_ids(con, env)
    finally:
        con.close()
    ok = False
    print(f"{len(rows)} saved login(s). Bookings use {len(needed)} of them.")
    for label, fernet in (("ENCRYPTION_KEY", new_fernet(env)), ("The key from DISCORD_BOT_TOKEN", token_fernet(env))):
        if fernet is None:
            print(f"{label}: not set.")
            continue
        logins = opened(rows, fernet)
        ok = ok or needed <= logins.keys()
        print(f"{label}: opens {len(logins)} of {len(rows)}, and {len(needed & logins.keys())} of the {len(needed)} that bookings use.")
    for line in blockers():
        print(f"In the way of a migration: {line}")
    return ok


def drop_token(repo: Path, env_path: Path, stamp: str) -> None:
    env = dotenv_values(env_path)
    if "DISCORD_BOT_TOKEN" not in env:
        print("Already done: .env has no DISCORD_BOT_TOKEN.")
        return
    if "DISCORD_BOT_TOKEN" in (repo / "bot.py").read_text():
        raise Stop("The bot.py here still needs DISCORD_BOT_TOKEN. Deploy the version without Discord first.")
    con = sqlite3.connect(repo / "data" / "users.db")
    try:
        rows, needed = read_rows(con), needed_ids(con, env)
    finally:
        con.close()
    logins = opened(rows, new_fernet(env))
    if not needed <= logins.keys() or opened(rows, token_fernet(env)).keys() - logins.keys():
        raise Stop("ENCRYPTION_KEY does not open every login yet, so the token stays. Run migrate first.")
    copy = back_up_env(env_path, stamp)
    write_env(env_path, without(env_path.read_text(), "DISCORD_BOT_TOKEN"))
    if "DISCORD_BOT_TOKEN" in dotenv_values(env_path):
        raise Stop(f"DISCORD_BOT_TOKEN is still in .env. Remove it by hand. The backup is {copy.name}.")
    print(f"Removed DISCORD_BOT_TOKEN from .env. ENCRYPTION_KEY opens {len(logins)} login(s). The backup, {copy.name}, still holds the token.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Move the saved logins to an ENCRYPTION_KEY.")
    parser.add_argument("command", choices=("check", "migrate", "drop-token"))
    parser.add_argument("--repo", type=Path, default=Path("."), help="the bot's checkout (default: the current folder)")
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    env_path = (repo / ".env").resolve()
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    try:
        for path in (env_path, repo / "data" / "users.db", repo / "bot.py"):
            if not path.exists():
                raise Stop(f"{path.name} is not in {repo}. Run this from the bot's checkout.")
        if args.command == "check":
            return 0 if check(repo, env_path) else 1
        (migrate if args.command == "migrate" else drop_token)(repo, env_path, stamp)
        return 0
    except Stop as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
