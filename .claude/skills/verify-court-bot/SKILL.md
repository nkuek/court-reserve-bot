---
name: verify-court-bot
description: Prove that court-reserve-bot works by running the real bot.py against local stubs. It covers the HTTP API behind the Courts panel, a scheduled booking, and the WhatsApp, roster, and court-offer loops. Use after a change to bot.py, utils/, or an API route, before a deploy, or when asked to run or verify the bot. It never logs in to CourtReserve.
---

# Verify the court bot

One script copies this checkout's `*.py` and `utils/` to a temp folder, starts the real `bot.py` there, and drives it over HTTP. It tests uncommitted changes too.

## Launch

```sh
.claude/skills/verify-court-bot/verify.py
```

It takes about half a minute and stops itself at 270 seconds. Exit code 0 means that every check passed. Exit code 1 means that a check failed, a check was blocked, or the run was stopped. The last line names the failed checks.

The script picks the interpreter: this checkout's `.venv`, then the one that `.task-gate` names. With neither, it prints the setup command and exits 1. It installs nothing.

The bot is ready when its log says `HTTP API listening on 127.0.0.1:<port>`. The script reads the port from that line, so it can only talk to the bot that it started.

## Doctor

```sh
.claude/skills/verify-court-bot/verify.py --doctor
```

It changes nothing. It prints the checkout, the commit, the number of uncommitted files, and the interpreter, and it checks that the interpreter has the bot's packages. Every run starts with it.

## Drive

| Check | What it proves |
|---|---|
| `start` | The real `bot.py` starts with no Discord client and answers `GET /health` |
| `auth` | 401 with no token and with a wrong token |
| `schedule-create` | `POST /schedules` stores the right run time for a one-time booking |
| `schedule-actions` | Pause, resume, skip, cancel, and delete each change the stored row |
| `book` | `POST /book` starts `court_booking.py` with the right flags, lists the task, and alerts Clawd Office |
| `quiet-window` | `/book` and `/availability` answer 409 at 19:40, 20:14, 20:40, and 21:14, and work at 19:39, 20:15, 20:39, and 21:15 |
| `courts` | `GET /courts` and `GET /courts/players` |
| `loop-polls` | The poll dispatcher sends one due post to the right group, once |
| `loop-outbox` | The outbox relay posts one final lineup, once |
| `loop-members` | The member sync runs again, and sends four digits of a number at most |
| `loop-roster` | The roster loop skips the quiet window, then syncs only the booker's courts, once |
| `loop-offers` | A group reply takes an offered court, and the bot moves the reservation |
| `restart` | The schedule and the saved login survive a restart |
| `due-booking` | The schedule from `schedule-create` starts `court_booking.py` once, 0 to 5 seconds after its due time |
| `due-booking-alerts` | One alert with the result and the "Are you playing?" question reaches Clawd Office, and `GET /prompts` lists the question |
| `upload-replaced`, `no-upload` | The run reached the log upload, and no real upload function ran |
| `no-outside-calls` | The bot connected only to the stub's port and started no unexpected program |
| `routes` | Every route in `ROUTES` is covered or skipped by name |
| `clean-logs` | The bot is still up, with no error and no password in its logs |
| `cleanup` | No process and no temp folder is left |

To prove that the checks can fail, run `verify.py --break-scheduler`. It leaves the scheduler off in the temp copy. `due-booking` must fail, the checks that need it say `BLOCKED`, and the exit code is 1.

When you add a route, `routes` fails until you add it to `COVERED` with a call, or to `SKIPPED` with a reason. Both are in `verify.py`.

### What the launcher changes

`launch.py` changes only these things in the temp copy, and everything else is the bot's own code:

- A guard blocks every connection but the stub's. A `verify blocked a connection` error comes from it, not from the bot.
- One made-up login is saved before the first start.
- The three scripts that log in to CourtReserve are the ones in `stubs/`.
- The log upload is a recorder.
- The quiet window reads a wall time that the script sets. Every other clock is real.
- The five group loops run each second, not each 5 seconds, minute, 5 minutes, or hour.

The wait for the scheduled booking is shortened too. The API sets a run time two days ahead. The script stops the bot, moves that row's run time to ten seconds ahead, and starts the bot again.

### What it does not prove

- A real CourtReserve login, booking, cancel, transfer, or availability check, and all of `court_booking.py`, `check_slots.py`, and `roster_sync.py`.
- A real WhatsApp post, the sidecar in `whatsapp/`, the real sign-up app, and the real Clawd Office. The stub's replies follow the bot's own client code.
- A failed booking, the 9 PM try that follows a failed 8 PM one, and the failure notices through `DISCORD_WEBHOOK_URL`.
- The bot Mac: its settings, its database, autodeploy, and launchd.
- The routes on the `skipped` lines, the weekly timer, the reminder an hour before a run, and the 5-minute sweep after its first pass.

The unit tests cover part of that list. Run them with the command in `.task-gate`.

## Evidence

Each run writes a new folder under `/tmp/claude-scratch/verify-court-bot/`, and prints its path. `--evidence <folder>` picks another place. Cleanup never deletes it.

- `transcript.txt`: each API call with its reply, and each check's result.
- `results.json`: the verdict and the checks.
- `bot-1.log` and `bot-2.log`: the bot before and after the restart.
- `stub-requests.jsonl`: what the bot sent to Clawd Office, the sign-up app, and WhatsApp.
- `stub_booking.jsonl`, `stub_slots.jsonl`, and `stub_roster.jsonl`: what each stand-in script was asked to do.
- `verify_events.jsonl`: uploads, blocked connections, and programs started.

For a failed check, read its section in `transcript.txt`, then the bot log.

## Cleanup

The script stops the bot's process group and deletes the temp folder on success, failure, Ctrl-C, a kill, and the time cap. Only `kill -9` skips that. After one, look for `verify-court-bot-*` in `$TMPDIR`, and for a process that runs `verify_launch.py`.

## Side by side

Runs can overlap. Each has its own folder, database, key, and ports. No run touches the live bot.

## Safety

`launch.py` refuses to start outside a temp copy, with a `.env` file, or when the URL for Clawd Office, the sign-up app, or the WhatsApp sidecar is not the stub's. Keep those guards: the sidecar's default URL, `127.0.0.1:8765`, can be a real one.

## Feature map

[`features/README.md`](features/README.md) lists each feature, how a person reaches it, and what proves it. A change that adds or changes a feature updates its file and `verify.py`.
