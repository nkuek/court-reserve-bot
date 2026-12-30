# Schedules

A person schedules a booking for a play date or for every week. The bot books the court when its booking window opens, then asks if they are playing.

## Sub-features

- `schedule-create` makes a one-time booking.
- `schedule-actions` pauses, resumes, skips, cancels, and deletes a weekly one.
- `restart` keeps schedules across a restart.
- `due-booking` runs the booking at its time.
- `due-booking-alerts` sends the result and the question in one alert.

## How to get to it (user POV)

- Open the Courts panel in Clawd Office, which calls `/schedules`.
- Wait for the run time. The bot starts the booking itself.
- Read the alert, then the open question in the Courts panel, which calls `GET /prompts`.

## Driving it with verify.py

Preconditions: none.

- **Create.** `POST /schedules` with `kind: once`, a date eight days ahead, 21:00, and courts 5C and 7A. The stored run time is 20:55, six days before the play date.
- **Change.** Each action on a weekly schedule changes `enabled` or `skip_next` in the database. A deleted schedule leaves the database and `GET /schedules`.
- **Come due.** The script moves the one-time row's run time while the bot is stopped, then starts the bot. `court_booking.py` runs once with `--date latest`, `--courts 5C,7A`, and `--no-wait`. The one-time row is gone after the run.
- **Alerts.** Clawd Office gets one `prompt` alert and no `booking_ok`. Its title names the court, the day, and the time, and asks the question. Its `replaces` is the run's reminder id, which the script marks as delivered while the bot is stopped. `GET /prompts` lists the question.

## The 9 PM try

A scheduled 8 PM booking that surely got no court saves a one-time schedule for 9 PM the same night. The script does not drive this. `tests/test_fallback_9pm.py` does.

## Gotchas

- Moving a row's run time does nothing while the bot runs, because its timer already sleeps until the old time. Restart the bot after the move.
- The bot deletes a one-time schedule whose run time passed before it started. Leave enough time for the start.
- `--break-scheduler` stops only the timers that a restart sets. A schedule made through the API starts its own timer.
- The log prints `Background scheduler started` with `--break-scheduler` too. Trust `due-booking`, not that line.
- Answering the question is not driven, because an answer can cancel or move a court.
