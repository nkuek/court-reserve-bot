"""Stands in for court_booking.py. It books nothing: it writes down its flags and prints the line that a won court prints."""

import json
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

argv = sys.argv[1:]


def flag(name):
    return argv[argv.index(name) + 1] if name in argv else None


hidden = ["***" if i and argv[i - 1] == "--password" else a for i, a in enumerate(argv)]
has_password = bool(flag("--password"))
with Path("data/stub_booking.jsonl").open("a") as f:
    f.write(json.dumps({"argv": hidden, "has_password": has_password, "at": time.time()}) + "\n")

when = flag("--date")
ahead = 6 if when == "latest" else 0 if when == "today" else int(re.fullmatch(r"\+(\d+)d", when)[1])
day = (datetime.now(ZoneInfo("America/New_York")) + timedelta(days=ahead)).strftime("%Y-%m-%d")
court = re.search(r"\d[A-D]", flag("--courts") or flag("--court") or "5A")[0]
result = {"success": True, "date": day, "court": f"Pickleball Court {court} (Bubble B)", "court_short": court, "private": "--private" in argv}
print("stub booking run")
print(f"===RESULT_JSON==={json.dumps(result)}===END_RESULT_JSON===")
