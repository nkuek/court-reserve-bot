"""Run scripts/autodeploy.sh to check how a requirements.txt change installs into the bot's venv.

It reuses the throwaway repo and stand-ins from test_autodeploy_sidecar. The bot Mac's venv was built by uv and has
no pip, so a fake python here can lack pip, and a fake uv logs its runs.
"""

import unittest

from tests.test_autodeploy_sidecar import AutodeployHarness

# FAKE_PYTHON from test_autodeploy_sidecar, plus a pip module that answers unless NO_PIP is set. Its installs go to
# $T/pip_runs. A venv with no pip fails the way the bot Mac's did.
FAKE_PYTHON = """#!/bin/sh
case "$2" in
  *send_discord_notification*) printf '%s\\n' "$3" >>"$T/notices"; exit 0 ;;
  *in_quiet_window*) exit 1 ;;
esac
if [ "$1 $2" = "-m pip" ]; then
  if [ -n "$NO_PIP" ]; then echo "$0: No module named pip"; exit 1; fi
  shift 2
  [ "$1" = install ] && echo "$*" >>"$T/pip_runs"
  exit 0
fi
[ "$1" = bot.py ] && touch "$T/bot_started"
exit 0
"""

# Logs its arguments to $T/uv_runs and exits UV_EXIT, default 0.
FAKE_UV = """#!/bin/sh
echo "$*" >>"$T/uv_runs"
exit "${UV_EXIT:-0}"
"""


class AutodeployRequirementsTest(AutodeployHarness):
    def setUp(self):
        super().setUp()
        self.python = self.stub("python", FAKE_PYTHON)
        self.stub("uv", FAKE_UV)

    def make_repo_with_requirements_change(self):
        """A clone two commits behind upstream: the sidecar change from make_repo, then a requirements.txt bump."""
        self.make_repo("97.12")
        other = self.t / "other"
        self.git("clone", str(self.t / "up.git"), str(other), cwd=self.t)
        (other / "requirements.txt").write_text("aiohttp>=3.14.4\n")
        self.git("add", "requirements.txt", cwd=other)
        self.git("commit", "-m", "raise a floor", cwd=other)
        self.git("push", cwd=other)
        self.nvm_node("98.1.0")

    def runs(self, name):
        path = self.t / name
        return path.read_text().splitlines() if path.exists() else []

    def test_venv_without_pip_installs_requirements_with_uv_and_deploys(self):
        self.make_repo_with_requirements_change()
        result = self.run_deploy(MODE="serve", NO_PIP="1")
        self.assertEqual(result.returncode, 0, self.deploy_log())
        self.assertEqual(self.runs("uv_runs"), [f"pip install --python {self.python} -r requirements.txt"])
        self.assertIn("deployed", self.deploy_log())
        self.assertEqual(self.notices(), "")
        self.assertTrue((self.t / "bot_started").exists())

    def test_venv_with_pip_keeps_installing_with_pip(self):
        self.make_repo_with_requirements_change()
        result = self.run_deploy(MODE="serve")
        self.assertEqual(result.returncode, 0, self.deploy_log())
        self.assertEqual(self.runs("pip_runs"), ["install -r requirements.txt"])
        self.assertEqual(self.runs("uv_runs"), [])
        self.assertIn("deployed", self.deploy_log())

    def test_failed_uv_install_notifies_and_retries_without_restarting(self):
        self.make_repo_with_requirements_change()
        result = self.run_deploy(MODE="serve", NO_PIP="1", UV_EXIT="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("uv pip install failed", self.notices())
        self.assertFalse((self.t / "bot_started").exists())
        self.assertTrue((self.repo / "logs" / "autodeploy.pending").exists(), "the deploy should be retried")


if __name__ == "__main__":
    unittest.main()
