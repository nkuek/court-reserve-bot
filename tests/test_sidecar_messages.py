import json
import shutil
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BAILEYS = Path("whatsapp", "node_modules", "@whiskeysockets", "baileys", "lib", "index.js")

# Stands in for the Baileys socket. Everything else comes from the real library.
FAKE_BAILEYS = """
import { EventEmitter } from "node:events";
export * from "%(lib)s";
export const fetchLatestBaileysVersion = async () => ({ version: [2, 3000, 0] });
export const useMultiFileAuthState = async () => ({ state: { creds: { registered: true }, keys: {} }, saveCreds() {} });
export const makeCacheableSignalKeyStore = (keys) => keys;
export default function makeWASocket() {
  const ev = new EventEmitter();
  globalThis.fakeEv = ev;
  setTimeout(() => ev.emit("connection.update", { connection: "open" }), 0);
  return { ev, user: { id: "me@s.whatsapp.net" } };
}
"""

REGISTER = """
import { register } from "node:module";
register("data:text/javascript," + encodeURIComponent(`
  export async function resolve(spec, ctx, next) {
    if (spec === "@whiskeysockets/baileys") return { url: "%(fake)s", shortCircuit: true };
    // A task worktree has no node_modules, so packages resolve from the checkout that has them.
    if (/^[@a-z]/.test(spec) && !spec.startsWith("node:")) return next(spec, { ...ctx, parentURL: "%(whatsapp)s" });
    return next(spec, ctx);
  }`));
"""

# The messages carry no pushName, which keeps the sidecar from writing names.json in the checkout.
# The test- IDs never match a real member that names.json already holds.
DRIVE = """
await import("%(server)s");
const port = process.env.WHATSAPP_PORT;
const deadline = Date.now() + 10000;
while (!globalThis.fakeEv || !(await fetch(`http://127.0.0.1:${port}/health`).then((r) => r.json()).catch(() => ({}))).connected) {
  if (Date.now() > deadline) throw new Error("sidecar never connected");
  await new Promise((r) => setTimeout(r, 20));
}
const group = (id, text, key = {}) => ({ key: { id, remoteJid: "g1@g.us", participant: "test-" + id + "@lid", participantAlt: "test-" + id + "@s.whatsapp.net", fromMe: false, ...key }, message: { conversation: text } });
globalThis.fakeEv.emit("messages.upsert", { type: "notify", messages: [
  group("a", "take 8A"),
  { ...group("b", ""), message: { ephemeralMessage: { message: { extendedTextMessage: { text: "Take 7B" } } } } },
  group("mine", "take 8A", { fromMe: true }),
  group("other", "take 8A", { remoteJid: "g2@g.us" }),
  group("dm", "take 8A", { remoteJid: "dm@s.whatsapp.net" }),
  { ...group("photo", ""), message: { imageMessage: {} } },
]});
globalThis.fakeEv.emit("messages.upsert", { type: "append", messages: [group("old", "take 8A")] });
const read = (since) => fetch(`http://127.0.0.1:${port}/messages?since=${since}`).then((r) => r.json());
const all = await read(0);
console.log(JSON.stringify({ all, after: await read(all[0]?.at ?? 0) }));
process.exit(0);
"""


def _baileys() -> Path | None:
    """The worktree's node_modules, else the main checkout's, which a task worktree shares."""
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=ROOT, capture_output=True, text=True)
    for base in (ROOT, Path(common.stdout.strip()).parent):
        if (base / BAILEYS).exists():
            return base / BAILEYS
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SidecarMessagesTest(unittest.TestCase):
    def test_messages_returns_only_new_member_text_in_the_group_after_the_cursor(self):
        lib = _baileys()
        if not shutil.which("node") or not lib:
            self.skipTest("node or the sidecar's node_modules is missing")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "fake.mjs").write_text(FAKE_BAILEYS % {"lib": lib.as_uri()})
            whatsapp = lib.parents[4] / "package.json"
            (tmp / "register.mjs").write_text(REGISTER % {"fake": (tmp / "fake.mjs").as_uri(), "whatsapp": whatsapp.as_uri()})
            (tmp / "drive.mjs").write_text(DRIVE % {"server": (ROOT / "whatsapp" / "server.js").as_uri()})
            env = {"PATH": shutil.os.environ["PATH"], "WHATSAPP_PORT": str(_free_port()), "WHATSAPP_GROUP_JID": "g1@g.us", "WHATSAPP_AUTH_DIR": str(tmp / "auth")}
            run = subprocess.run(["node", "--import", str(tmp / "register.mjs"), str(tmp / "drive.mjs")], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        out = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertIsInstance(out["all"], list, f"GET /messages answered {out['all']}")
        got = [(m["id"], m["from"], m["fromAlt"], m["name"], m["text"]) for m in out["all"]]
        self.assertEqual(got, [("a", "test-a@lid", "test-a@s.whatsapp.net", None, "take 8A"), ("b", "test-b@lid", "test-b@s.whatsapp.net", None, "Take 7B")])
        self.assertLess(out["all"][0]["at"], out["all"][1]["at"])
        self.assertEqual([m["id"] for m in out["after"]], ["b"])


if __name__ == "__main__":
    unittest.main()
