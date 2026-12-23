# Court offers and rosters

A member takes a short court by replying in the group. The bot also copies each lineup onto the CourtReserve reservation.

## Sub-features

- `loop-offers` posts an offer, reads the replies, and moves the court.
- `loop-roster` copies a changed lineup.

## How to get to it (user POV)

- Reply to an offer in the WhatsApp group with its phrase, such as `take 8B`.
- Change a lineup in the sign-up app.

## Driving it with verify.py

Preconditions: the stub app lists the offer or the lineup only after the loop has run once.

- **Offer.** The group gets the offer once. The stub sidecar returns one reply with the phrase and one with `8BC`. Only the first one takes the court. `roster_sync.py` gets a `transfer` job for the member's CourtReserve name, and the app records the new booker.
- **Roster.** At 19:55 the loop reads nothing. At 12:00 `roster_sync.py` gets one job, for the booker's court and not for the other member's court, and the app gets the result.

## Gotchas

- A reply counts only when its time is after the offer's post and before the cutoff.
- A lineup syncs again only when its players change.
- The script that edits CourtReserve is a stand-in, and the edit itself is unproved.
