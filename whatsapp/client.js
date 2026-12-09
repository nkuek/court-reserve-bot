// Holds one linked-device WhatsApp session and exposes the few calls the sidecar needs.
import makeWASocket, {
  Browsers,
  DisconnectReason,
  fetchLatestBaileysVersion,
  makeCacheableSignalKeyStore,
  normalizeMessageContent,
  proto,
  useMultiFileAuthState,
} from "@whiskeysockets/baileys";
import { readFileSync, rmSync, writeFileSync } from "node:fs";
import pino from "pino";
import qrcode from "qrcode-terminal";

/** Session keys live here. Deleting the folder forces a fresh link. */
export const authDir = () =>
  process.env.WHATSAPP_AUTH_DIR ?? new URL("./auth/", import.meta.url).pathname;

/** WhatsApp display names seen in chats, by participant ID. Group metadata rarely carries names. */
const namesFile = () => new URL("./names.json", import.meta.url).pathname;

/** Delay before reopening the socket after a non-fatal disconnect. */
const RECONNECT_MS = 5000;

/** Group text messages kept for GET /messages. The court offer check reads them every few seconds. */
const MESSAGE_LOG_SIZE = 1000;

export function createClient({ phone, onLinked, log }) {
  const logger = pino({ level: "silent" });
  let sock = null;
  let connected = false;
  let pairingRequested = false;
  const names = new Map();
  const groupLog = [];
  let lastAt = 0;
  try {
    for (const [id, name] of Object.entries(JSON.parse(readFileSync(namesFile(), "utf8")))) names.set(id, name);
  } catch {
    // No names seen yet.
  }
  function rememberName(id, name) {
    if (!id || !name || names.get(id) === name) return;
    names.set(id, name);
    writeFileSync(namesFile(), JSON.stringify(Object.fromEntries(names), null, 2));
  }

  function logGroupMessage(m) {
    const jid = m.key.remoteJid;
    if (!jid?.endsWith("@g.us")) return;
    // Disappearing-message wrappers hide the text one level down. Edits arrive as protocol
    // messages with no text here, so an edit never claims a court.
    const content = normalizeMessageContent(m.message);
    const text = content?.conversation ?? content?.extendedTextMessage?.text;
    if (!text) return;
    // The receive time, bumped to stay unique, lets the last message read serve as the next cursor.
    lastAt = Math.max(Date.now(), lastAt + 1);
    groupLog.push({
      at: lastAt,
      jid,
      id: m.key.id,
      from: m.key.participant,
      fromAlt: m.key.participantAlt ?? null,
      name: m.pushName || names.get(m.key.participant) || null,
      text,
    });
    if (groupLog.length > MESSAGE_LOG_SIZE) groupLog.shift();
  }

  /** Text messages others sent a group after `since`, oldest first. */
  function groupMessages(jid, since) {
    return groupLog.filter((m) => m.jid === jid && m.at > since).map(({ jid: _, ...m }) => m);
  }

  async function start() {
    const { state, saveCreds } = await useMultiFileAuthState(authDir());
    const { version } = await fetchLatestBaileysVersion();

    sock = makeWASocket({
      version,
      logger,
      auth: {
        creds: state.creds,
        keys: makeCacheableSignalKeyStore(state.keys, logger),
      },
      // The library default. Other identities have been rejected at pairing time.
      browser: Browsers.macOS("Chrome"),
      // An "online" linked device silences push notifications on the phone.
      markOnlineOnConnect: false,
      syncFullHistory: false,
    });

    sock.ev.on("creds.update", saveCreds);

    // A group message carries its sender's own display name. Messages may name the sender by
    // a phone-number ID and an anonymous ID, so both get remembered.
    // Only "notify" messages are new. History sync replays old ones as "append".
    sock.ev.on("messages.upsert", ({ messages, type }) => {
      for (const m of messages) {
        if (m.key.fromMe) continue;
        if (type === "notify") logGroupMessage(m);
        if (!m.pushName) continue;
        rememberName(m.key.participant, m.pushName);
        rememberName(m.key.participantAlt, m.pushName);
      }
    });
    sock.ev.on("contacts.upsert", (contacts) => {
      for (const c of contacts) rememberName(c.id, c.notify || c.name);
    });

    sock.ev.on("connection.update", async (update) => {
      const { connection, lastDisconnect, qr } = update;

      if (qr && !state.creds.registered) {
        if (phone) {
          if (!pairingRequested) {
            pairingRequested = true;
            const code = await sock.requestPairingCode(phone);
            log(`Pairing code: ${code}`);
            log("WhatsApp > Linked devices > Link a device > Link with phone number instead");
          }
        } else {
          qrcode.generate(qr, { small: true });
          log("Scan with WhatsApp > Linked devices > Link a device");
        }
      }

      if (connection === "open") {
        connected = true;
        log(`Connected as ${sock.user?.id ?? "unknown"}`);
        onLinked?.();
      }

      if (connection === "close") {
        connected = false;
        pairingRequested = false;
        const code = lastDisconnect?.error?.output?.statusCode;
        const reason = lastDisconnect?.error?.message ?? "";
        if (code === DisconnectReason.loggedOut) {
          if (state.creds.registered) {
            log(`Logged out by WhatsApp. Delete ${authDir()} and link again.`);
            process.exit(1);
          }
          // A pairing attempt that expired leaves half-made creds the server now rejects.
          log("Pairing attempt expired, starting over with fresh keys");
          rmSync(authDir(), { recursive: true, force: true });
        } else {
          log(`Connection closed (status ${code ?? "unknown"} ${reason}), reconnecting`);
        }
        setTimeout(start, RECONNECT_MS);
      }
    });
  }

  async function listGroups() {
    const groups = await sock.groupFetchAllParticipating();
    return Object.values(groups).map((g) => ({ id: g.id, subject: g.subject }));
  }

  async function sendPoll(jid, { question, options, selectableCount = 1 }) {
    const sent = await sock.sendMessage(jid, {
      poll: { name: question, values: options, selectableCount },
    });
    return sent?.key?.id ?? null;
  }

  /** Members of a group, with the display name when one has been seen. */
  async function groupMembers(jid) {
    const meta = await sock.groupMetadata(jid);
    return meta.participants.map((p) => ({
      id: p.id,
      phone: p.phoneNumber?.split("@")[0] ?? (p.id.endsWith("@s.whatsapp.net") ? p.id.split("@")[0] : null),
      name: names.get(p.id) || names.get(p.phoneNumber) || p.notify || p.name || null,
    }));
  }

  // A mention needs both the ID in `mentions` and "@<id number>" in the text, which WhatsApp
  // then shows as the person's name.
  // WhatsApp only offers pins of 24 hours, 7 days, or 30 days. A failed pin leaves the message sent.
  async function sendText(jid, text, mentions = [], pinSeconds = 0) {
    const sent = await sock.sendMessage(jid, { text, mentions });
    const result = { id: sent?.key?.id ?? null, pinned: false };
    if (pinSeconds && sent?.key) {
      try {
        await sock.sendMessage(jid, { pin: sent.key, type: proto.PinInChat.Type.PIN_FOR_ALL, time: pinSeconds });
        result.pinned = true;
      } catch (e) {
        result.pinError = e.message;
      }
    }
    return result;
  }

  return {
    start,
    listGroups,
    sendPoll,
    sendText,
    groupMembers,
    groupMessages,
    isConnected: () => connected,
    me: () => sock?.user?.id ?? null,
  };
}
