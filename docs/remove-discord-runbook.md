# Put the version without Discord on the bot Mac

Run these steps once, in this order, from this Mac. Step 6 removes Discord
booking for everyone.

## Before you start

Go on only when each of these is true:

- Nick has said to deploy. Nick did so on 2026-12-23, and dropped the wait for a hand-off
  from the app. None had succeeded: CourtReserve refused that day's try because the
  player was at the reservation limit.
- It is not between 19:40 and 20:15 or between 20:40 and 21:15 Eastern, and will not be for the next 30 minutes.
- `scripts/remote.sh status` shows one bot, and no booking is running.
- `scripts/remote.sh exec 'git status --porcelain'` prints nothing.
- Nobody else is about to push `discord-bot`.

Run every step from the main checkout, on `discord-bot`. Until step 6 the migration
script is only in this task's worktree, so set this first in each terminal:

```bash
migrate() {
  script=scripts/migrate_encryption_key.py
  [ -f "$script" ] || script=.worktrees/court-bot-remove-discord/$script
  scripts/remote.sh exec ".venv/bin/python - $1" < "$script"
}
```

The script prints counts and file names only. It never prints a login, a key, or
a token. It is piped in because an extra file in the checkout stops autodeploy.

## Move the login to its own key

1. Pause autodeploy, so nothing restarts the bot halfway:
   `scripts/remote.sh autodeploy-uninstall`
2. Look first: `migrate check`. "The key from DISCORD_BOT_TOKEN" must open every
   login that bookings use. It also names bot.py as running, which step 3 fixes.
   If it opens fewer, turn autodeploy back on as in step 11, and stop here.
3. Stop the bot: `scripts/remote.sh stop --force`
4. Migrate: `migrate migrate`. It backs up `data/users.db` to `data/backups/` and
   `.env` to `.env.bak-<time>`, adds `ENCRYPTION_KEY` to `.env`, re-encrypts the
   logins, and reads each one back. Write down the two backup names it prints. If
   it prints "Stopped", read the reason. Restore the two backups if it says to.
   Otherwise it has changed nothing, so start the bot again. If the connection drops before it prints "Re-encrypted", run it again
   before you start the bot. It finishes the job, or says it is already done.
5. Start the bot, which is still the Discord version: `scripts/remote.sh start`.
   It uses `ENCRYPTION_KEY` when that is set. Then run `migrate check`. The
   `ENCRYPTION_KEY` line must open every login that bookings use, and the Courts
   panel must load.

## Deploy the version without Discord

6. Merge and push: `task done court-bot-remove-discord`, then push `discord-bot` to
   origin.
7. Deploy: `scripts/remote.sh deploy`. It pulls, installs `requirements.txt`, and
   restarts the bot. A deploy it refuses says why only in the deploy log, so
   step 8 is the proof that it ran.
8. Check all of these:
   - `scripts/remote.sh logs 60` shows "HTTP API listening", "Background scheduler
     started", and "All 1 CourtReserve login(s) that bookings use can be read". The
     count is higher if another user owns a schedule.
   - `scripts/remote.sh exec '.venv/bin/python saved_login.py check'` says the login
     that bookings use is readable.
   - `scripts/remote.sh exec 'sqlite3 data/users.db "SELECT id, enabled FROM schedules ORDER BY id"'`
     lists 37, 38, 40, and 47, and the log has a "Next run at" line for each one that
     is on.
   - The Courts panel loads the courts and the four schedules.

## Take the token away

9. Remove it: `migrate drop-token`. It refuses unless `ENCRYPTION_KEY` opens the
   logins and the deployed `bot.py` does not use the token.
10. Restart and repeat step 8: `scripts/remote.sh restart`
11. Turn autodeploy back on: `scripts/remote.sh autodeploy-install`
12. After the next scheduled booking works, Nick deletes the bot's application in the
    Discord Developer Portal. Keep the webhook: it belongs to the channel, not to the
    application.
13. Delete the `.env.bak-*` files, which still hold the token, once nobody needs to go
    back. Keep a copy of `ENCRYPTION_KEY` in a password manager: without it, the saved
    login must be typed in again. Then delete this file,
    `scripts/migrate_encryption_key.py`, and `tests/test_migrate_encryption_key.py`
    from the repo.

The second user's saved login stays in `users.db`. The migration re-encrypts it with
the others, or leaves it as it is when the old key does not open it. Only Nick decides
whether to delete that row.

## Go back

- **Before step 6:** stop the bot, copy the two backups over `data/users.db` and
  `.env`, and start the bot.
- **After step 6, with the token still in `.env`:** revert the merge on `discord-bot`,
  push, and run `scripts/remote.sh deploy`. The Discord version runs with
  `ENCRYPTION_KEY`, so leave the database alone.
- **After step 9:** copy `.env.bak-<time>` from step 9 over `.env` first, then revert
  as above. This stops working once Nick deletes the application in step 12.

After any of these, or after stopping at step 4, turn autodeploy back on as in step 11.
Do it only once `origin/discord-bot` holds the version you want running.

Never restore the `users.db` backup after step 5 without its `.env`. The two hold
matching keys, and the backup also loses any schedule changed since.
