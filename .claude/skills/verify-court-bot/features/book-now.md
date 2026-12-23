# Book now

A person books a court inside the six-day window, or looks at the free slots. The bot refuses both from 19:40 to 20:15 Eastern, while scheduled bookings race for courts.

## Sub-features

- `book` starts a booking, lists it as a task, and sends its result.
- `quiet-window` refuses to log in during the race.

## How to get to it (user POV)

- Book from the Courts panel in Clawd Office, which calls `POST /book` and then `GET /tasks`.
- Look at free slots, which calls `GET /availability`.

## Driving it with verify.py

Preconditions: none.

- **Book.** `POST /book` for court 7B, private. The stand-in script gets the date as `+2d`, the court's full name, `--private`, and `--no-wait`. `GET /tasks` shows `done`, and Clawd Office gets `Booked court 7B`. A private booking asks no question.
- **Inside the window.** At 19:40 and 20:14, both routes answer 409 `quiet_window` with a `retry_at` of 20:15, and no script starts.
- **Outside the window.** At 19:39 and 20:15, both routes work.

## Gotchas

- The bot caches each date's availability for a minute, and a cached answer skips the quiet window. Ask for a new date after each clock change.
- `POST /tasks/{id}/cancel` is not driven, because the stand-in script ends at once.
- A failed booking is not driven. `tests/test_api_routes.py` covers its alert.
