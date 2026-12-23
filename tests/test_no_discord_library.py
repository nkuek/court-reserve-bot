"""The bot runs without the discord.py library, which requirements.txt does not install."""

import ast
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def imported_modules(source: str) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.add(node.module or "")
    return names


class NoDiscordLibraryTest(unittest.TestCase):
    def test_no_module_imports_discord(self):
        listed = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "*.py"], cwd=ROOT, capture_output=True, text=True, check=True)
        paths = [p for p in listed.stdout.split("\0") if p and (ROOT / p).exists()]
        self.assertIn("bot.py", paths)
        found = [p for p in paths if any(m.split(".")[0] == "discord" for m in imported_modules((ROOT / p).read_text()))]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
