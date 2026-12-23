# Group posts

The WhatsApp group gets a sign-up post for each booked day and the final lineup. The sign-up app gets the member list, so an organizer can link names to people.

## Sub-features

- `loop-polls` sends a queued post when it is due.
- `loop-outbox` posts a final lineup.
- `loop-members` shares the member list.

## How to get to it (user POV)

- Read the group. Nobody starts these posts by hand.

## Driving it with verify.py

Preconditions: the bot runs with a made-up group ID, and the sidecar URL is the stub's.

- **Sign-up post.** The script queues one due post through `utils/poll_queue.py`. The stub sidecar gets one message for that group, with a seven-day pin, and the queue row is marked sent.
- **Lineup.** The stub app lists one lineup. The group gets it once with its tag, and the app hears that it was posted.
- **Members.** The app gets a second list, so the loop ran again. A member with no name shows as `••` and four digits.

## Gotchas

- In production the queued post names no group, and the sidecar uses its own. The check names one to prove that the bot passes it on.
- The dispatcher stays off without `WHATSAPP_GROUP_JID`, and no error says so.
- The real loops run each minute, or each hour for members. The launcher runs them each second.
- The stand-in `court_booking.py` queues no post. The real one does that, and the step from a booking to its post is unproved here.
