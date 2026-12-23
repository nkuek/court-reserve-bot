"""Stands in for check_slots.py. It reports two free courts at 9 PM without a login."""

import json
import sys
from pathlib import Path

argv = sys.argv[1:]
with Path("data/stub_slots.jsonl").open("a") as f:
    f.write(json.dumps({"date": argv[argv.index("--date") + 1]}) + "\n")
print("===JSON_START===")
print(json.dumps({"slots": {"Pickleball Court #7A (Bubble B)": ["9:00 PM"], "Pickleball Court 5C (Bubble B)": ["8:30 PM", "9:00 PM"]}}))
print("===JSON_END===")
