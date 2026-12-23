# Court bot verification map

Read this index before you change a check. Each file says what a person does, which check does the same, and what proves it.

## Baseline

- Run `verify.py --doctor` first. It must name this checkout.
- Every run starts from an empty database, one saved login, and the stub's data. No feature needs setup by hand.
- Never point `verify.py` at a bot that it did not start.

## Proof

- An action counts as proven only with its result: the stored row, the flags a script got, or the request a stub got.
- The checks run in one order and share one bot. A check that needs an earlier one says `BLOCKED` when that one failed.
- Report a `skipped` route as unproved, even when another route does something similar.

## Features

- [Schedules](./schedules.md): make, change, and delete a scheduled booking, and the booking that runs when it comes due.
- [Book now](./book-now.md): book a court at once, see the task, and check free slots.
- [Booked courts](./booked-courts.md): the list of booked courts, and who can take one.
- [Group posts](./group-posts.md): the WhatsApp sign-up post, the final lineup, and the member list.
- [Court offers and rosters](./offers-and-rosters.md): a member takes a short court, and lineups reach CourtReserve.
