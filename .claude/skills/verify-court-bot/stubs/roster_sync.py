"""Stands in for roster_sync.py. It writes down the CourtReserve jobs and reports each one done."""

import json
import sys
from pathlib import Path

DONE = {"cancel": "cancelled", "transfer": "transferred", None: "edited"}

jobs = json.load(sys.stdin)
with Path("data/stub_roster.jsonl").open("a") as f:
    for job in jobs:
        f.write(json.dumps(job) + "\n")
results = [{"date": j["date"], "court": j["court"], "status": DONE[j.get("action")]} for j in jobs]
print(f"===RESULT_JSON==={json.dumps(results)}===END_RESULT_JSON===")
