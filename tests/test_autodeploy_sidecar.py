"""Run scripts/autodeploy.sh against a throwaway repo to check how it restarts the WhatsApp sidecar.

Each test builds a clone that is one commit behind its upstream, with a pending change under
whatsapp/. Stand-ins on PATH replace python, node, ps, pgrep and sleep, and tmux runs on its own
socket, so no real bot, sidecar or Discord webhook is touched.
"""

import hashlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEPLOY_LIMIT_S = 180
SCRIPT = ROOT / "scripts" / "autodeploy.sh"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
}

# Records each Discord notice. Exits 1 for the quiet-window check, which means "outside the window".
FAKE_PYTHON = """#!/bin/sh
case "$2" in
  *send_discord_notification*) printf '%s\\n' "$3" >>"$T/notices"; exit 0 ;;
  *in_quiet_window*) exit 1 ;;
esac
[ "$1" = bot.py ] && touch "$T/bot_started"
exit 0
"""

# Shows a bot.py only after the fake python started one. The pid is past the system's pid range,
# so the script's kill on it can only fail.
FAKE_PS = """#!/bin/sh
[ -f "$T/bot_started" ] && echo "99999999 00:01 python bot.py"
exit 0
"""

# A node that reports VERSION. Run on server.js, it logs which binary ran and then serves /health
# (MODE=serve) or crashes the way Node 14 did on Baileys (MODE=crash).
FAKE_NODE = """#!/bin/sh
case "$1" in -v|--version) echo "v%(version)s"; exit 0 ;; esac
echo "$0" >>"$T/node_runs"
if [ "$MODE" = hang ]; then
  exec /bin/sleep 300
fi
if [ "$MODE" = serve ]; then
  exec "%(python)s" -m http.server "$WHATSAPP_PORT" --bind 127.0.0.1
fi
echo "Error [ERR_MODULE_NOT_FOUND]: Cannot find package 'stream'"
exit 1
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class AutodeployHarness(unittest.TestCase):
    """The throwaway repo, stand-ins, and readers. It holds no tests, so other files can build on it."""

    def setUp(self):
        # tmux sockets must fit in about 100 bytes, so keep the temp path short.
        self.t = Path(tempfile.mkdtemp(prefix="ad", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.bin = self.t / "bin"
        self.bin.mkdir()
        self.home = self.t / "home"
        self.home.mkdir()
        (self.t / "tmux").mkdir()
        self.repo = self.t / "repo"
        self.port = free_port()
        self.env = {
            **{k: v for k, v in os.environ.items() if k not in ("TMUX", "COURTBOT_NODE")},
            **GIT_ENV,
            "T": str(self.t),
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "TMUX_TMPDIR": str(self.t / "tmux"),
            "COURTBOT_TMUX": "adtest",
            "COURTBOT_PYTHON": str(self.bin / "python"),
            "WHATSAPP_PORT": str(self.port),
            "MODE": "crash",
        }
        self.addCleanup(lambda: subprocess.run(["tmux", "kill-server"], env=self.env, capture_output=True))
        self.stub("python", FAKE_PYTHON)
        self.stub("ps", FAKE_PS)
        self.stub("pgrep", "#!/bin/sh\nexit 1\n")
        # Ten times faster than real sleep, so the script's 30s bot wait takes 3s. The script sleeps whole seconds,
        # so the shell moves the decimal point itself: an awk per call cost over a second on a busy Mac.
        self.stub("sleep", '#!/bin/sh\nn=$1; [ ${#n} -lt 2 ] && n=0$n\nexec /bin/sleep "${n%?}.${n#"${n%?}"}"\n')

    def stub(self, name, body, where=None):
        path = (where or self.bin) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        path.chmod(0o755)
        return path

    def node(self, version, where):
        return self.stub("node", FAKE_NODE % {"version": version, "python": sys.executable}, where)

    def nvm_node(self, version):
        return self.node(version, self.home / ".nvm" / "versions" / "node" / f"v{version}" / "bin")

    def git(self, *args, cwd=None):
        subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env, check=True, capture_output=True)

    def make_repo(self, floor, pending=("server.js",)):
        """A clone one commit behind upstream, where the pending commit changes whatsapp/.

        A floor of None writes a package.json with no engines field. pending names the whatsapp/ files the
        pending commit changes."""
        upstream = self.t / "up.git"
        self.git("init", "--bare", "-b", "main", str(upstream), cwd=self.t)
        self.git("clone", str(upstream), str(self.repo), cwd=self.t)
        (self.repo / "scripts").mkdir()
        shutil.copy(SCRIPT, self.repo / "scripts" / "autodeploy.sh")
        wa = self.repo / "whatsapp"
        wa.mkdir()
        engines = f'  "engines": {{\n    "node": ">={floor}"\n  }}\n' if floor else ""
        (wa / "package.json").write_text(f'{{\n  "private": true,\n{engines}}}\n')
        (wa / "health").write_text('{"connected":true}\n')
        (wa / "server.js").write_text("// v1\n")
        (wa / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
        (self.repo / ".gitignore").write_text("logs/\n.env\n")
        self.git("add", "-A")
        self.git("commit", "-m", "base")
        self.git("push", "-u", "origin", "main")
        for name in pending:
            with open(wa / name, "a") as f:
                f.write("\n")
        self.git("commit", "-am", "change the sidecar")
        self.git("push")
        self.git("reset", "--hard", "HEAD~1")
        # A host that already installed the base lockfile, so only the pending commit decides whether npm ci runs.
        (self.repo / "logs").mkdir(exist_ok=True)
        lock = (wa / "package-lock.json").read_bytes()
        (self.repo / "logs" / "whatsapp-lock.sha256").write_text(hashlib.sha256(lock).hexdigest() + "\n")

    def start_old_sidecar(self):
        subprocess.run(["tmux", "new-session", "-d", "-s", "adtest-wa", "/bin/sleep 300"], env=self.env, check=True)

    def sidecar_alive(self):
        return subprocess.run(["tmux", "has-session", "-t", "=adtest-wa"], env=self.env, capture_output=True).returncode == 0

    def run_deploy(self, *args, **env):
        # The script bounds its own waits; this limit only stops a real hang. The sidecar health loop starts about
        # 90 programs, which took over 60 s on a Mac where each start cost a quarter second.
        return subprocess.run(
            ["bash", str(self.repo / "scripts" / "autodeploy.sh"), *args],
            env={**self.env, **env}, capture_output=True, text=True, timeout=DEPLOY_LIMIT_S,
        )

    def wait_for_port(self, port):
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    return
            subprocess.run(["/bin/sleep", "0.05"])
        self.fail(f"nothing listened on {port}")

    def notices(self):
        path = self.t / "notices"
        return path.read_text() if path.exists() else ""

    def node_runs(self):
        path = self.t / "node_runs"
        return path.read_text().split() if path.exists() else []

    def deploy_log(self):
        path = self.repo / "logs" / "autodeploy.log"
        return path.read_text() if path.exists() else ""


class AutodeploySidecarTest(AutodeployHarness):

    def test_dry_run_names_the_newest_node_that_meets_the_engines_floor(self):
        self.make_repo("97.12")
        self.nvm_node("97.11.9")
        self.nvm_node("97.12.0")
        newest = self.nvm_node("98.1.0")
        out = self.run_deploy("--dry-run").stdout
        self.assertIn(f"sidecar node: {newest} (v98.1.0, needs >=97.12)", out)

    def test_dry_run_refuses_when_no_node_meets_the_floor(self):
        self.make_repo("97.12")
        self.nvm_node("97.11.9")
        out = self.run_deploy("--dry-run").stdout
        self.assertIn("sidecar node: REFUSE (no node >=97.12", out)
        self.assertIn("v97.11.9", out)

    def test_dry_run_refuses_without_an_engines_floor(self):
        self.make_repo(None)
        self.nvm_node("98.1.0")
        out = self.run_deploy("--dry-run").stdout
        self.assertIn("sidecar node: REFUSE (could not read a node >= floor", out)

    def test_courtbot_node_wins_over_a_newer_nvm_node(self):
        self.make_repo("97.12")
        self.nvm_node("99.0.0")
        chosen = self.node("98.1.0", self.t / "chosen")
        out = self.run_deploy("--dry-run", COURTBOT_NODE=str(chosen)).stdout
        self.assertIn(f"sidecar node: {chosen} (v98.1.0, needs >=97.12)", out)

    def test_courtbot_node_that_is_not_a_node_is_refused(self):
        self.make_repo("97.12")
        self.nvm_node("98.1.0")
        out = self.run_deploy("--dry-run", COURTBOT_NODE=str(self.t / "missing" / "node")).stdout
        self.assertIn("is not a working node", out)

    def test_old_node_is_refused_and_the_running_sidecar_is_left_alone(self):
        self.make_repo("20.12")
        old = self.node("14.17.0", self.t / "old")
        self.start_old_sidecar()
        result = self.run_deploy(COURTBOT_NODE=str(old))
        self.assertEqual(result.returncode, 1)
        self.assertTrue(self.sidecar_alive(), "the old sidecar was stopped for a node that cannot run it")
        self.assertEqual(self.node_runs(), [])
        self.assertIn(f"COURTBOT_NODE {old} is v14.17.0, but whatsapp/package.json needs node >=20.12", self.notices())
        self.assertFalse((self.t / "bot_started").exists())
        self.assertTrue((self.repo / "logs" / "autodeploy.pending").exists(), "the deploy should be retried")

    def test_sidecar_that_dies_after_restart_posts_a_failure(self):
        self.make_repo("97.12")
        self.nvm_node("98.1.0")
        result = self.run_deploy()
        self.assertEqual(result.returncode, 1)
        self.assertIn("whatsapp sidecar exited right after restart", self.notices())
        self.assertNotIn("deployed", self.deploy_log())
        self.assertFalse((self.t / "bot_started").exists())

    def test_sidecar_that_never_answers_health_posts_a_failure(self):
        self.make_repo("97.12")
        self.nvm_node("98.1.0")
        result = self.run_deploy(MODE="hang")
        self.assertEqual(result.returncode, 1)
        self.assertIn("whatsapp sidecar did not answer /health within 30s", self.notices())
        self.assertFalse((self.t / "bot_started").exists())

    def test_old_sidecar_that_keeps_the_port_blocks_the_restart(self):
        self.make_repo("97.12")
        self.nvm_node("98.1.0")
        # Started outside tmux, so killing the session does not stop it.
        squatter = subprocess.Popen(
            [sys.executable, "-m", "http.server", str(self.port), "--bind", "127.0.0.1"],
            cwd=self.repo / "whatsapp", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(squatter.wait)
        self.addCleanup(squatter.kill)
        self.wait_for_port(self.port)
        result = self.run_deploy(MODE="serve")
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"an old whatsapp sidecar still answers on port {self.port}", self.notices())
        self.assertEqual(self.node_runs(), [])

    def test_port_comes_from_dotenv_when_the_environment_has_none(self):
        self.make_repo("97.12")
        self.nvm_node("98.1.0")
        dotenv_port = free_port()
        (self.repo / ".env").write_text(f'WHATSAPP_GROUP_JID=x@g.us\nWHATSAPP_PORT="{dotenv_port}"\n')
        squatter = subprocess.Popen(
            [sys.executable, "-m", "http.server", str(dotenv_port), "--bind", "127.0.0.1"],
            cwd=self.repo / "whatsapp", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(squatter.wait)
        self.addCleanup(squatter.kill)
        self.wait_for_port(dotenv_port)
        env = {k: v for k, v in self.env.items() if k != "WHATSAPP_PORT"}
        result = subprocess.run(
            ["bash", str(self.repo / "scripts" / "autodeploy.sh")],
            env=env, capture_output=True, text=True, timeout=DEPLOY_LIMIT_S,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"still answers on port {dotenv_port}", self.notices())

    def test_healthy_restart_runs_the_chosen_node_and_deploys(self):
        self.make_repo("97.12")
        self.nvm_node("97.11.9")
        newest = self.nvm_node("98.1.0")
        self.start_old_sidecar()
        result = self.run_deploy(MODE="serve")
        self.assertEqual(result.returncode, 0, self.deploy_log())
        self.assertEqual(self.node_runs(), [str(newest)])
        self.assertTrue(self.sidecar_alive())
        self.assertEqual(self.notices(), "")
        self.assertIn("deployed", self.deploy_log())


if __name__ == "__main__":
    unittest.main()
