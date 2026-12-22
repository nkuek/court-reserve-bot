import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).parent.parent

# The last module calls asyncio.run, which fails while a leaked Playwright loop runs.
MODULES = ["test_date_picker", "test_debug_snapshot", "test_edit_reservation", "test_find_reservation", "test_schedule_private_flag"]


class MissingBrowserTest(unittest.TestCase):
    def test_a_missing_chromium_fails_only_the_browser_tests_and_names_the_browser(self):
        with tempfile.TemporaryDirectory() as empty:
            run = subprocess.run(
                [sys.executable, "-m", "unittest", *(f"tests.{m}" for m in MODULES)],
                cwd=REPO, env={**os.environ, "PLAYWRIGHT_BROWSERS_PATH": empty},
                capture_output=True, text=True, timeout=120,
            )
        self.assertEqual(run.stderr.count("BrowserType.launch: Executable doesn't exist"), 5, run.stderr[-3000:])
        self.assertNotIn("asyncio.run() cannot be called from a running event loop", run.stderr)
        self.assertNotIn("Playwright Sync API inside the asyncio loop", run.stderr)


if __name__ == "__main__":
    unittest.main()
