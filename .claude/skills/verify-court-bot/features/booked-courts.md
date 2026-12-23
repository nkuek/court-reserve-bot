# Booked courts

A person sees every court that the group booked, which ones are theirs, and who can take one over.

## Sub-features

- `courts` lists the booked courts and one court's players.

## How to get to it (user POV)

- Open the Courts panel in Clawd Office, which calls `GET /courts`.
- Choose Hand off on a court, which calls `GET /courts/players`.

## Driving it with verify.py

Preconditions: the stub sign-up app has two courts on the date, one booked by the bot's booker.

- **List.** `GET /courts` marks 7A as `mine` and 8A as not.
- **Players.** `GET /courts/players` leaves out the booker and marks the waitlisted player.

## Gotchas

- `POST /courts/cancel`, `/courts/handoff`, and `/courts/leave` are not driven. `tests/test_api_courts.py` covers them against fakes.
- The bot caches the list for a minute. Change the date range to get a fresh one.
