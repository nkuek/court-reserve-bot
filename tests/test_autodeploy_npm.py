"""Run scripts/autodeploy.sh to check that a change to the sidecar's package files reinstalls its modules.

It reuses the throwaway repo and stand-ins from test_autodeploy_sidecar. A fake npm sits beside each fake node.
"""

import hashlib
import unittest

from tests.test_autodeploy_sidecar import AutodeployHarness

# Logs one tab-separated line per run: its own path, the node first on PATH, its arguments, its folder, and
# whether the old sidecar's tmux session was still up. Exits NPM_EXIT, default 0.
FAKE_NPM = """#!/bin/sh
if tmux has-session -t "=adtest-wa" 2>/dev/null; then old=up; else old=down; fi
printf '%s\\t%s\\t%s\\t%s\\t%s\\n' "$0" "$(command -v node)" "$*" "$(pwd -P)" "$old" >>"$T/npm_runs"
exit "${NPM_EXIT:-0}"
"""


class AutodeployNpmTest(AutodeployHarness):
    def nvm_node_and_npm(self, version):
        node = self.nvm_node(version)
        return node, self.stub("npm", FAKE_NPM, node.parent)

    def npm_runs(self):
        path = self.t / "npm_runs"
        return [line.split("\t") for line in path.read_text().splitlines()] if path.exists() else []

    def check_npm_ci_runs_before_the_restart(self, changed):
        self.make_repo("97.12", pending=(changed,))
        self.nvm_node_and_npm("97.11.9")
        node, npm = self.nvm_node_and_npm("98.1.0")
        self.start_old_sidecar()
        result = self.run_deploy(MODE="serve")
        self.assertEqual(result.returncode, 0, self.deploy_log())
        self.assertEqual(
            self.npm_runs(),
            [[str(npm), str(node), "ci --no-audit --no-fund", str((self.repo / "whatsapp").resolve()), "up"]],
        )
        self.assertEqual(self.node_runs(), [str(node)])
        self.assertIn("deployed", self.deploy_log())
        self.assertEqual(self.stamp(), self.lock_sum())

    def stamp(self):
        path = self.repo / "logs" / "whatsapp-lock.sha256"
        return path.read_text().strip() if path.exists() else None

    def lock_sum(self):
        return hashlib.sha256((self.repo / "whatsapp" / "package-lock.json").read_bytes()).hexdigest()

    def test_up_to_date_checkout_with_unstamped_modules_reinstalls_once(self):
        # The poll that pulls this script runs the old body, which deploys with no npm ci. The next poll sees no
        # new commit, and must still notice that the installed modules predate the lockfile.
        self.make_repo("97.12", pending=("package-lock.json",))
        self.git("pull", "--ff-only")
        (self.repo / "logs" / "whatsapp-lock.sha256").unlink()
        node, npm = self.nvm_node_and_npm("98.1.0")
        self.start_old_sidecar()
        result = self.run_deploy(MODE="serve")
        self.assertEqual(result.returncode, 0, self.deploy_log())
        self.assertEqual([run[0] for run in self.npm_runs()], [str(npm)])
        self.assertEqual(self.node_runs(), [str(node)])
        self.assertIn("were not installed from this package-lock.json", self.deploy_log())
        self.assertEqual(self.stamp(), self.lock_sum())
        result = self.run_deploy(MODE="serve")
        self.assertEqual(result.returncode, 0, self.deploy_log())
        self.assertEqual(len(self.npm_runs()), 1, "a stamped lockfile was installed again")

    def test_lockfile_change_runs_npm_ci_with_the_chosen_node_before_the_restart(self):
        self.check_npm_ci_runs_before_the_restart("package-lock.json")

    def test_package_json_change_runs_npm_ci_too(self):
        self.check_npm_ci_runs_before_the_restart("package.json")

    def test_sidecar_code_change_alone_skips_npm_ci(self):
        self.make_repo("97.12")
        node, _ = self.nvm_node_and_npm("98.1.0")
        result = self.run_deploy(MODE="serve")
        self.assertEqual(result.returncode, 0, self.deploy_log())
        self.assertEqual(self.npm_runs(), [])
        self.assertEqual(self.node_runs(), [str(node)])

    def test_failed_npm_ci_keeps_the_old_sidecar_and_retries(self):
        self.make_repo("97.12", pending=("package-lock.json",))
        self.nvm_node_and_npm("98.1.0")
        self.start_old_sidecar()
        result = self.run_deploy(MODE="serve", NPM_EXIT="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("npm ci in whatsapp/ failed", self.notices())
        self.assertTrue(self.sidecar_alive(), "the old sidecar was stopped although the install failed")
        self.assertEqual(self.node_runs(), [])
        self.assertFalse((self.t / "bot_started").exists())
        self.assertTrue((self.repo / "logs" / "autodeploy.pending").exists(), "the deploy should be retried")
        self.assertNotEqual(self.stamp(), self.lock_sum(), "a failed install was stamped as done")

    def test_no_npm_beside_the_node_fails_before_stopping_the_sidecar(self):
        self.make_repo("97.12", pending=("package-lock.json",))
        node = self.nvm_node("98.1.0")
        self.start_old_sidecar()
        result = self.run_deploy(MODE="serve")
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"no npm beside {node}", self.notices())
        self.assertTrue(self.sidecar_alive())
        self.assertEqual(self.node_runs(), [])


if __name__ == "__main__":
    unittest.main()
