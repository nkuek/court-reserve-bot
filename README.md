# CourtReserve Booking Bot

Automated booking scripts for CourtReserve using Playwright. Book courts with precise timing.

## Features

- **Court Booking**: Automatically book pickleball courts with customizable time and duration
- **Direct API Mode**: Fires HTTP POST requests directly at click time — no browser UI interaction needed during the booking race
- **Check Availability**: View available time slots for any date
- **Date Selection**: Book for today, tomorrow, or up to 6 days in advance
- **Wait Until**: Schedule scripts to run at a specific time (e.g., when booking windows open)
- **Closing Time Handling**: Automatically adjusts duration if it would exceed facility closing time (23:00)
- **Background bot**: Runs the schedules and an HTTP API that the Courts panel in Clawd Office uses
- **Scheduling**: Set up weekly and one-time bookings

## Prerequisites

- Python 3.11+
- Playwright (installed automatically)

## Installation

### Using uv (Recommended)

[uv](https://docs.astral.sh/uv/) is a fast Python package installer and resolver.

```bash
# Install uv (macOS/Linux)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Or with Homebrew
brew install uv

# Create virtual environment and install dependencies
uv venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
uv pip install -r requirements.txt

# Install Playwright browsers
playwright install chromium
```

Run `playwright install chromium` again whenever the `playwright` version changes. Each version launches only its own Chromium build.

### Using pip

```bash
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

## Configuration

Create a `.env` file:

```bash
# Required: CourtReserve credentials
EMAIL=your-email@example.com
PASSWORD=your-password

# Optional: Discord webhook for notifications
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...

# Required for bot.py: the key that encrypts the saved login, and the user id the login and schedules belong to
ENCRYPTION_KEY=...
ADMIN_USER_IDS=...

# Optional: Run browser in headless mode
HEADLESS=false
```

## Usage

### Court Booking

```bash
# Book a 2-hour slot at 9 PM using direct API (recommended)
# Waits until 2 minutes before 9 PM, then fires HTTP requests at 9 PM
python court_booking.py --time 21:00 --duration 2 --direct

# Dry run — verify the payload without actually booking
python court_booking.py --time 21:00 --duration 2 --direct --no-wait --dry-run

# Execute immediately (skip waiting)
python court_booking.py --time 21:00 --duration 2 --direct --no-wait

# Book for a specific date
python court_booking.py --time 21:00 --duration 2 --direct --date 12/15 --no-wait

# Book for tomorrow
python court_booking.py --time 21:00 --duration 2 --direct --date tomorrow --no-wait

# Wait until a specific time (e.g., when booking window opens at 7 AM)
python court_booking.py --time 21:00 --duration 2 --direct --wait-until 07:00

# Try more courts (default: top 3 available, 0 = no limit)
python court_booking.py --time 21:00 --duration 2 --direct --max-courts 5

# Tune direct API timing offsets in milliseconds (default shown)
python court_booking.py --time 21:00 --duration 2 --direct --direct-offsets="-1000,-750,-500,-250,0"

# Disable pre-fire latency probes if you want the smallest possible request footprint
python court_booking.py --time 21:00 --duration 2 --direct --no-direct-latency-probes

# Specify preferred courts in priority order
python court_booking.py --time 21:00 --duration 2 --direct --courts 5C,5D,6D

# Parallel browser mode (legacy — uses multiple Chrome instances)
python court_booking.py --time 21:00 --duration 2 --parallel --attempts 5
```

> **Booking Modes:**
> - `--direct` (recommended): Uses one browser for setup, logs a few low-volume latency probes, then fires lightweight HTTP POST requests at configured timing offsets around the target time. Fastest and lowest resource usage.
> - `--parallel`: Spawns multiple Chrome instances that each fill out and submit the form. Uses more resources but doesn't rely on hardcoded form data.
> - Neither flag: Sequential mode — tries courts one at a time in a single browser.
>
> Both the CLI and the HTTP API default to waiting until 2 minutes before the reservation time. Use `--no-wait`, or `wait: false` in the API, for immediate execution.

### Check Availability

```bash
# Check available slots for the latest date
python check_slots.py

# Check for a specific date
python check_slots.py --date tomorrow
```

## The bot

`bot.py` is a background program with no chat client. It runs the schedules, the
[HTTP API](#http-api), the [WhatsApp posts](#whatsapp-group-sign-up-post), and
the roster sync. The Courts panel in Clawd Office is its screen.

### Setup

1. Add an encryption key to `.env`. Keep it: without it, nobody can open the
   saved login.
   ```bash
   python -c 'from cryptography.fernet import Fernet; print("ENCRYPTION_KEY=" + Fernet.generate_key().decode())' >> .env
   ```
2. Set `ADMIN_USER_IDS` in `.env` to one number. The saved login and the
   schedules are stored under it, so changing it later orphans them.
3. Save the CourtReserve login, then start the bot:
   ```bash
   python saved_login.py set
   python bot.py
   ```

### Changing the CourtReserve password

On the bot Mac, run:

```bash
.venv/bin/python saved_login.py set     # asks for the email and password, and never prints them
.venv/bin/python saved_login.py check   # says whether each saved login can be read
```

The next booking uses the new login, with no restart. `set` saves what you type and
does not try it against CourtReserve. Without a terminal it reads two lines from
stdin: the email, which may be empty to keep the saved one, then the password.

Roster sync, cancels, hand-offs, and the command-line scripts sign in with `EMAIL` and
`PASSWORD` from `.env`. When they are the same account, change those too, then restart
the bot, but never from 19:40 to 20:15 or from 20:40 to 21:15 Eastern. The bot reads `.env` only when it starts.

At startup the bot checks that it can read each login its bookings need. If it
cannot, it posts one notice to the Discord webhook and one to Clawd Office.

## HTTP API

The bot serves a small HTTP API, so Clawd Office can check courts, book, and
answer booker prompts. The server runs on its own thread and never blocks the
scheduler.

Set these in `.env`:

```bash
COURTBOT_API_TOKEN=...          # required: clients send it as a bearer token
COURTBOT_API_PORT=8770          # optional, 8770 by default
COURTBOT_API_HOST=0.0.0.0       # optional, every interface by default
COURTBOT_API_DISCORD_ID=...     # optional: the user id whose login the API uses
```

The server stays off while `COURTBOT_API_TOKEN` is unset, and the bot logs one
line saying so. The API acts as one user: it books with that user's
saved CourtReserve login. Without `COURTBOT_API_DISCORD_ID`, the bot uses the
only id in `ADMIN_USER_IDS`. With neither, the server does not start, and the log
says why. A port already in use also leaves the server off and the bot running.

On the Mac mini, the macOS firewall must allow incoming connections to Python,
or the LAN cannot reach the port.

Every request needs `Authorization: Bearer $COURTBOT_API_TOKEN`, or it gets a
401. Bodies and replies are JSON. An error reply is `{error, message}`.

| Route | What it does |
| ----- | ------------ |
| `GET /health` | `{ok: true, version}`, where `version` is the short git SHA |
| `GET /availability?date=YYYY-MM-DD` | Open courts by start time. Logs in to CourtReserve, takes up to 90 seconds, and caches each date for 60 seconds |
| `POST /book` | `{date, time, duration, courts?, private?, wait?}`. Starts a booking and returns `{task_id}` |
| `GET /tasks` | Running booking runs, from the API or a schedule, and the last 20 finished |
| `POST /tasks/{id}/cancel` | Stops a running task and returns it |
| `GET /prompts` | Unanswered booker prompts. `?all=1` adds answered ones |
| `POST /prompts/{id}` | `{action, player?}`. Answers a booker prompt and returns its new state |
| `GET /schedules` | The API user's schedules, in play terms, with `run_day`, `run_time`, `books_for`, `next_run`, `paused`, `skip_next`, and `running` |
| `POST /schedules` | `{kind, ...}`. Creates a schedule, starts its timer, and returns it. See below for each kind's fields |
| `POST /schedules/{id}/pause` | Pauses a schedule. `next_run` reads null until it is resumed |
| `POST /schedules/{id}/resume` | Resumes a paused schedule |
| `POST /schedules/{id}/skip` | Skips the next run once |
| `POST /schedules/{id}/cancel` | Skips this week's run: stops a run that is starting or in flight, leaves a run whose script has ended or that finished today as done, and otherwise sets `skip_next`. It never sets `skip_next` on a paused schedule. A `once` schedule is deleted instead, and the reply is `{ok: true}` |
| `DELETE /schedules/{id}` | Stops a run in flight and deletes the schedule. Returns `{ok: true}` |
| `GET /courts?from=&to=` | Booked courts from the sign-up app as `{courts: [{date, start, end, court, bookedBy, takenBy, offered, players, waitlist, mine}]}`. `mine` is true when `bookedBy` matches `SIGNUP_BOOKER_NAME`, case-insensitively, so the court sits on the bot's CourtReserve account. Both dates are optional `YYYY-MM-DD`; the app defaults to today through 30 days on and refuses over 60. Each range is cached for 60 seconds. Without the `SIGNUP_*` vars it answers `{courts: [], configured: false}` |
| `GET /courts/players?date=YYYY-MM-DD&court=6C` | Who a court can be handed to: everyone signed up for the session holding it, other than `SIGNUP_BOOKER_NAME` in any letter case, as `{players: [{name, crName, waitlisted}]}`, waitlist last. `crName` falls back to `name`. The date must be today through the booking window. Without the `SIGNUP_*` vars it answers `{players: [], configured: false}` |
| `POST /courts/cancel` | `{date, court}`. Cancels the reservation in CourtReserve, takes the court off the sign-up app, and returns `{ok, status, message}` once the job ends, about a minute. 409 `busy` while another job holds the court, and `quiet_window` while scheduled bookings run |
| `POST /courts/handoff` | `{date, court, to}`, where `to` is the player's CourtReserve name. Adds the court's other players to the reservation, then moves it to them, and returns `{ok, status, stillMine, message}`. A failed add stops before the move, with `ok` false and the booker still the holder. `message` names who was added, skipped, or left off. On every `transferred`, the bot takes `SIGNUP_BOOKER_NAME` off the court's session in the sign-up app; when the reservation also leaves the account, the app records them as the court's booker. A sign-up app failure leaves `ok` true and adds a sentence to `message` saying what didn't update. Same 409s as cancel |
| `POST /courts/leave` | `{date, court}`. Takes `SIGNUP_BOOKER_NAME` off the court's session in the sign-up app and returns `{ok: true, message}`. It runs no CourtReserve job, so the reservation stays, and the quiet window does not apply. 404 `not_found` when the app has no session for it, 502 `upstream` on any other app failure, and 503 `unavailable` without the `SIGNUP_*` vars |

For `book` and `once`, `day`, `date`, and `time` say when the game is played,
not when the bot runs. A booking run books the date 6 days ahead (`MAX_DAYS_AHEAD`), so
the bot runs 6 days before the game, 5 minutes before the slot. A `book` for
`{day: "monday", time: "20:00"}` runs every Tuesday at 19:55. The API takes no
run time, and a `time` before 00:05 is refused, because its run would fall on
the day before. A schedule saved with its own run time
keeps it, and reads back with that `run_time`.

- `book`, weekly: `{day, time, duration, courts?, private?}`. `day` is a
  lowercase weekday. `courts` is a priority list of short names, empty or absent
  for any court.
- `once`: `{date, time, duration, courts?, private?}`. The run is 6 days before
  `date`, and a run moment that has passed is a 400: use `POST /book` for a date
  inside the booking window. The bot deletes a `once` after it runs.

When a scheduled 8 PM booking gets no court, the bot saves a `once` for 9 PM on
the same date. It runs at 20:55 that night, with the same courts and `private`
flag, for the same duration up to two hours, because the courts close at 11 PM.
The failure alert says that the 9 PM try is coming.

- A restart keeps it. If the bot is down at 20:55 or restarts during the try,
  the try does not run again, and a `booking_failed` alert says to check CourtReserve.
- Pausing, cancelling, or deleting the 8 PM schedule stops it, and so does
  cancelling the `once` itself. Skip acts on the next 8 PM run and leaves it.
- There is none when the 8 PM run may have booked a court: a request timed out,
  got a gateway error or an unreadable reply, or the script died after its
  requests began. There is also none when CourtReserve says that the member
  already has a reservation, or when another schedule books 9 PM that night.

From 19:40 to 20:15 Eastern, and again from 20:40 to 21:15 for the 9 PM tries,
scheduled bookings race for courts, and the bot
refuses every call that would log in to CourtReserve: `/availability`, `/book`,
and the prompt actions `confirm_cancel` and `handoff`. Those get
a 409 `quiet_window` with `retry_at`. A cached availability answer is still
served. Task, schedule, and prompt listing work at all times, and so do the
schedule changes.

Each finished booking run sends one [alert](#clawd-office-alerts) to Clawd Office:
`prompt`, `booking_ok`, or `booking_failed`.

```bash
curl -H "Authorization: Bearer $COURTBOT_API_TOKEN" http://courtbot.local:8770/health
# {"ok": true, "version": "d68eff8"}
```

## Clawd Office alerts

The bot also posts its notices to the Clawd Office board, as alerts on
`$CLAWD_OFFICE_URL/api/court/alerts`. Set both of these in `.env`:

```bash
CLAWD_OFFICE_URL=https://clawd-office.tail795fe1.ts.net   # the board's tailnet address
CLAWD_OFFICE_COURT_TOKEN=...                              # sent as the bearer token
CLAWD_OFFICE_PROXY=http://127.0.0.1:1055                  # optional, see below
```

The board accepts only a loopback or a `.ts.net` Host, so a LAN address does
not work.

`CLAWD_OFFICE_PROXY` is for a Mac that joins the tailnet through a userspace
tailscaled, which has no tunnel interface, so a direct connection to the board
fails. Start tailscaled with `--outbound-http-proxy-listen=127.0.0.1:1055` and
set the variable to that address. Only alert posts use the proxy. CourtReserve
and Discord traffic does not. Leave it unset on a Mac that reaches the board
directly.

Alerts are off while the URL or the token is unset. The bot logs that once
and sends nothing. When posts fail, the bot logs one warning per outage with
the cause, and names the proxy if one is set.

What gets sent, by kind:

- `roster`: Roster Sync Failed and Roster Sync Needs a Hand.
- `cancel_note`: Court Cancel Failed, Court Cancelled, and Court Needs Cancelling.
- `info`: WhatsApp Post Not Sent, Court Takeover Not Subbed, Sign-up App Not
  Updated, Bot auto-deploy failed, a schedule's one-hour reminder, and a skipped
  scheduled run.
- `prompt`: a booked court and the "Are you playing?" question in one alert, with
  the `playing` and `cant_play` actions. It is the only alert that booking sends.
- `booking_ok`: a finished booking run that sent no `prompt`. That covers a
  private booking, a bot with no sign-up app, a result with no court or date, a
  prompt that could not be stored or queued, and a court booked again after
  the board already got its question.
- `booking_failed`: a failed booking run, a scheduled run that could not start,
  a 9 PM try that the bot missed, and a saved login that the bot cannot read.

Each finished run sends exactly one of these three, whether a schedule or the
HTTP API started it. A cancelled run sends none, unless its script booked the
court before the cancel reached it.

Each alert is a JSON object with these fields:

| Field | Value |
| --- | --- |
| `id` | The same for one event, however often the bot sends it |
| `kind`, `title`, `body` | The kind from the list above, and the text |
| `prompt_id`, `actions` | On `prompt` only: the stored prompt, and its buttons as `{id, label}` |
| `replaces` | Optional. The id of an earlier alert, 1 to 200 characters |

The board shows an alert with `replaces` in the earlier alert's place if the phone
still has it, and as a new notice if not. A scheduled run's outcome alert replaces
that run's reminder, `reminder-<schedule_id>-<YYYYMMDD>`. A booking started by hand
sends no `replaces`, and neither does a run whose reminder never went out.

The bot process queues each alert in `data/alert_outbox.json`, so a queued
alert survives a restart, and a background thread delivers the queue in order.
Each alert has an id that stays the same for one event, so the board shows it
once however often the bot finds the same problem. A connection error, a
timeout, a 5xx, a 401, or a 403 keeps the alert and retries with the same id,
waiting 30 seconds at first and doubling up to 5 minutes. Any other 4xx drops
the alert. An alert still unsent after 24 hours is dropped with an error in the
log. The Sign-up App Not Updated notice and the auto-deploy notice come from
short-lived processes, so each makes one attempt and is not retried.

Failures also go to the Discord webhook, which needs no bot account. The board's
Mac sleeps, so the webhook is the backup. Reminders, skipped runs, and the `prompt`
question go to the board only.

## WhatsApp group sign-up post

After a successful booking the bot lists the court in the pickleball sign-up app, with
`SIGNUP_BOOKER_NAME` as the booker, who is signed up and placed on that court. At noon
the following day it posts the app's sign-up post to the WhatsApp group: the date, the
courts, spots left, the sign-up link, and the passcode, and pins it for 7 days. The post
is written at send time, so it's current. A second court booked for the same day joins the
same post. When noon the next day would land after sign-ups close (noon the day before
the session), the post goes out right away.

Polls queued before this change still send as Yes/No polls.

After a booking, the bot stores an "Are you playing?" prompt and sends Clawd Office one alert
that says the court is booked and asks the question. The Courts panel shows the prompt with "I'm playing" and "I can't play". The booker starts signed up.
Prompts are kept in `data/booker_prompts.json`, so they outlast a restart.

"I can't play" opens a menu: keep the court, cancel it, or hand it to one of that day's
sign-ups from the app, waitlist last. The booker stays on the sign-up list until they pick,
and each of the three takes them off it. Cancelling asks to confirm, cancels the
reservation in CourtReserve with "Cancel" as the reason, and takes the court off the app.
Handing off first adds the court's other players to the reservation in one save, then swaps the
booker out for the chosen player through Sub. That save also takes the chosen player off if
roster sync already added them, with a placeholder in their place if the reservation would drop
below four players. The others come from the court's own lineup once the app has
drawn it, and from the session's sign-ups before that, without the waitlist. A player with no
CourtReserve match is skipped, and players past six on the court are left off in sign-up order.
The result and its alert name both. If CourtReserve refuses a player, or the sign-up list can't
be read, the hand-off stops and the booker still holds the court. If the reservation
stays under the bot's account, the bot keeps managing it. If it moves to the new player's
account, the app records them as the court's booker, and the bot leaves it to them.

Once sign-ups close (noon the day before, after the app draws courts), the bot posts the
final lineup to the group. If someone then withdraws, it posts a note for whoever moves up
from the waitlist. Players the organizer has linked to a WhatsApp account in the app's Name
list get tagged in both. Every hour the bot shares the group's members with the app for that
picker: WhatsApp names where the sidecar has seen them, otherwise the last four digits of a
number. Full numbers stay on this machine.

Once a lineup is posted, the bot also copies each court's players onto the CourtReserve
reservation it booked (`roster_sync.py`, run every 5 minutes by `utils/roster_loop.py`). It only
acts when a court's lineup changes. One player replacing another goes through the reservation's
Sub button. Anything bigger goes through Edit Reservation in one save. Placeholders stay only
while the reservation needs them to reach four players. When CourtReserve rejects one player,
the bot leaves that player off and saves the rest. Names map to members by
exact search, and the bot's favorites break ties between members who share a name. Matches are
cached in `data/cr_members.json`. Unmatched names and failures go to Discord once per lineup.
Each sync also reports who missed the reservation to the sign-up app, which shows it on the lineup.
The loop skips 19:40 to 20:15 and 20:40 to 21:15, so it never logs in during the 19:55 bookings or their 20:55 tries.

When sign-ups close, the app keeps only as many courts as its sign-ups fill at four players
each, guests included, and drops the latest-added courts first. The same loop cancels each
dropped court the bot booked in CourtReserve, with "Cancel" as the reason, and reports it on
Discord. A dropped court another member booked gets a Discord note asking them to cancel it.

Configure the sign-up app in `.env`:

```bash
SIGNUP_APP_URL=https://pickleball-signup.nkuek1.workers.dev
SIGNUP_BOT_TOKEN=...      # matches the app's BOT_TOKEN secret
SIGNUP_BOOKER_NAME=Nick Kuek
```

Without these, bookings still succeed and nothing is posted.

A small Node sidecar in
`whatsapp/` holds a linked-device session for your own WhatsApp account, the same
mechanism WhatsApp Desktop uses. No second number is needed.

This uses an unofficial client library and is outside WhatsApp's terms of service.
A few polls a week to a group you already post in looks like normal use, but the
risk of Meta acting on the account is not zero.

### One-time setup

```bash
# On the bot machine (or via remote.sh exec)
cd whatsapp && npm install

# Link the account. Scan the QR from WhatsApp > Linked devices,
# or pass your number to get a pairing code instead.
./scripts/remote.sh wa-link
./scripts/remote.sh wa-link +15551234567

# Run the sidecar, then find the group's JID
./scripts/remote.sh wa-start
./scripts/remote.sh wa-groups
```

Put the JID in `.env` as `WHATSAPP_GROUP_JID=...@g.us` and restart the bot. Without
that variable both the queue and the sidecar are inert.

### How it runs

- `court_booking.py` queues the poll in `data/polls.db` when a booking lands.
- `bot.py` checks the queue every minute and sends anything due through the sidecar.
- A poll that cannot be sent keeps retrying for a day, then gives up and posts a
  Discord failure notice so it can be sent by hand.
- The sidecar listens on `127.0.0.1:8765` only. Override with `WHATSAPP_PORT` and
  `WHATSAPP_SIDECAR_URL` if that port is taken.
- Session keys live in `whatsapp/auth/`. Delete the folder and run `wa-link` again
  if WhatsApp logs the device out.

## Remote control over SSH

The bot runs on a separate Mac on the LAN, started by hand in a tmux session.
`scripts/remote.sh` wraps the common operations so they can be driven from this
machine (or by an agent) without an interactive shell.

### One-time bootstrap

These steps need a human — they authorize a key on the remote machine.

**1. Enable Remote Login on the bot Mac.** System Settings → General → Sharing →
Remote Login. Or, in a terminal on that machine:

```bash
sudo systemsetup -setremotelogin on
```

**2. Note its address and username.** On the bot Mac:

```bash
scutil --get LocalHostName   # e.g. mac-mini -> reachable as mac-mini.local
whoami
ipconfig getifaddr en0       # fallback if mDNS is flaky
```

Give it a static DHCP reservation in your router if you use the IP — a lease
change otherwise breaks the alias silently.

**3. Authorize your key.** From this machine, substituting the values above:

```bash
ssh-copy-id -i ~/.ssh/id_ed25519.pub USER@HOST
ssh USER@HOST 'echo ok'     # must succeed without a password prompt
```

**4. Add the `courtbot` alias** to `~/.ssh/config`:

```sshconfig
Host courtbot
  HostName mac-mini.local
  User USER
  IdentityFile ~/.ssh/id_ed25519
  IdentitiesOnly yes
  ServerAliveInterval 30
```

The scripts and the agent permission rules both key off the alias `courtbot`,
so the address can change later without touching anything else.

**5. Verify the remote side:**

```bash
./scripts/remote.sh doctor
```

This checks ssh, `tmux`, `git`, the venv interpreter and `.env`. Install
anything it reports as MISSING (`brew install tmux`).

### Daily use

```bash
./scripts/remote.sh status          # tmux session, bot process, git revision
./scripts/remote.sh pull            # git pull --ff-only on the remote
./scripts/remote.sh restart         # restart the bot's tmux session
./scripts/remote.sh deploy          # pull and restart now, if the guards allow
./scripts/remote.sh deploy --dry-run   # print the guard decision, sidecar node, and pending commits
./scripts/remote.sh logs 100        # last 100 log lines
./scripts/remote.sh follow          # stream the log
./scripts/remote.sh book --time 21:00 --duration 2   # one-off booking run
./scripts/remote.sh wa-start        # start the WhatsApp sidecar
./scripts/remote.sh wa-logs 100     # last 100 sidecar log lines
```

`bot.py` only logs to stdout, so `start` pipes it through `tee` into
`logs/bot.out`. That file is what `logs`/`follow` read — a bot started by hand
outside this script leaves nothing durable to tail.

If the remote paths differ from the defaults, drop a `scripts/remote.env`
(gitignored) next to the script:

```bash
COURTBOT_REPO=~/code/court-reserve-bot
COURTBOT_TMUX=bot
```

### Auto-deploy

`autodeploy-install` adds a launchd job on the bot Mac. Every minute it runs
`scripts/autodeploy.sh`, which fetches the checked-out branch's upstream. When
there are new commits, it runs `git pull --ff-only` and restarts the bot. It
also installs `requirements.txt` when that file changed, with the venv's pip or,
in a venv that uv built and so has no pip, with `uv pip install`, and
restarts the WhatsApp sidecar when `whatsapp/` changed. When
`whatsapp/package.json` or `whatsapp/package-lock.json` changed, it first runs
`npm ci` there with the npm beside the sidecar's node. It also runs `npm ci`,
with no new commit, when `logs/whatsapp-lock.sha256` does not match the
lockfile, because that file records the last lockfile it installed. The sidecar runs under
`COURTBOT_NODE` when that is set. Otherwise it runs under the newest node found
on PATH, under `~/.nvm`, or in Homebrew. Either way the node must meet the
`engines` floor in `whatsapp/package.json`. `deploy --dry-run` prints the node
it would use.

```bash
./scripts/remote.sh autodeploy-install     # safe to re-run
./scripts/remote.sh autodeploy-uninstall
```

The job refuses, and retries on the next poll, in three cases:

- Inside a quiet window from `utils/roster_loop.py` (19:40 to 20:15 and 20:40 to 21:15 Eastern).
- While a `court_booking.py` process runs, because a restart kills it.
- When the checkout has uncommitted changes.

Each refusal, deploy, and failure adds one line to `logs/autodeploy.log` on the
bot Mac. A pull failure leaves the old bot running. A failed pip, npm, or sidecar step after the pull is retried on the next poll, and
the bot is not restarted until it passes. The sidecar step fails when no node
meets the floor, which leaves the old sidecar running, or when the new sidecar
exits or does not answer `/health` within 30 seconds. A bot that is not alive
30 seconds after the restart counts as failed and stays down. Each of these
failures posts one Discord notice through `DISCORD_WEBHOOK_URL`, and one
Clawd Office alert when [those alerts](#clawd-office-alerts) are on. There is no rollback.

### Letting the agent drive it

Add these to the `permissions.allow` list in `.claude/settings.local.json` so
routine remote commands don't prompt each time:

```json
"Bash(./scripts/remote.sh:*)",
"Bash(scripts/remote.sh:*)",
"Bash(ssh courtbot:*)"
```

Scoping to the `courtbot` alias rather than `ssh:*` keeps the grant to this one
host.

## Project Structure

```
.
├── bot.py                    # Background bot: schedules and the HTTP API
├── constants.py              # Playwright browser setup
├── court_booking.py          # Court booking script
├── check_slots.py            # Check availability
├── saved_login.py            # Save or check the login that bookings use
├── requirements.txt          # Python dependencies
├── scripts/
│   └── remote.sh             # Drive the remote Mac deployment over SSH
├── whatsapp/
│   ├── server.js             # Loopback HTTP front for the WhatsApp session
│   └── client.js             # Linked-device session (Baileys)
└── utils/
    ├── alerts.py             # Clawd Office alerts, with a retrying outbox
    ├── api/                  # HTTP API server and its link to the bot
    ├── booking_date.py       # Date selection
    ├── direct_api.py         # Direct HTTP API booking (no browser UI)
    ├── discord.py            # Failure notices through a Discord webhook
    ├── exceptions.py         # Custom exceptions
    ├── login.py              # Login utility
    ├── loops.py              # Repeats a coroutine on an interval
    ├── poll_dispatcher.py    # Sends queued WhatsApp polls when due
    ├── poll_queue.py         # SQLite queue of pending polls
    ├── task_registry.py      # Running and recent booking runs, for the API
    ├── user_store.py         # User credential storage
    ├── wait.py               # Wait-until functionality
    └── whatsapp.py           # Poll wording and sidecar client
```

## Debugging

When running in headless mode (`HEADLESS=true`), the scripts automatically save debug snapshots (screenshot + HTML) to `data/debug/`. This helps diagnose issues when bookings fail.

To enable debug snapshots in headed mode:

```bash
DEBUG_SNAPSHOTS=true python court_booking.py --time 21:00 --duration 2 --no-wait
```

Debug files are saved at key moments:
- After clicking save button
- When errors occur
- On successful bookings

Only the last 20 snapshots are kept to save disk space.

## Troubleshooting

### Login fails

- Verify your `EMAIL` and `PASSWORD` in `.env`
- Check if your account requires 2FA

### Date not available

- Bookings open 6 days in advance at a specific time (usually 7 AM)
- Use `--wait-until` to wait for the booking window to open

### Court unavailable

- The script tries multiple courts in priority order
- All courts may already be booked at your requested time

### Booking says success but didn't work

- Check the debug snapshots in `data/debug/`
- Look for error modals or form validation issues in the HTML
