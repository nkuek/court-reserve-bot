#!/usr/bin/env bash
#
# Pull new commits and restart the bot. Runs on the bot Mac, from launchd or
# from `remote.sh deploy`.
#
# Usage: scripts/autodeploy.sh [--dry-run]
#   --dry-run  print the guard decision, the sidecar's node, and the pending commits; change nothing

set -uo pipefail

# launchd starts jobs with a bare PATH that excludes Homebrew, so tmux is not found.
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO" || exit 1
mkdir -p logs

SESSION="${COURTBOT_TMUX:-courtbot}"
WA_SESSION="$SESSION-wa"
PYTHON="${COURTBOT_PYTHON:-.venv/bin/python}"
# server.js reads the port from the environment first, then from .env, then 8765. Match it.
WA_PORT="${WHATSAPP_PORT:-$(sed -nE 's/^WHATSAPP_PORT=["'"'"']?([0-9]+).*/\1/p' .env 2>/dev/null | tail -n 1)}"
WA_PORT="${WA_PORT:-8765}"
LOGFILE="logs/bot.out"
WA_LOGFILE="logs/whatsapp.out"
DEPLOY_LOG="logs/autodeploy.log"
LOCK="logs/autodeploy.lock"

# Keep in sync with BOT_PS_CMD in remote.sh.
BOT_PS_CMD='out=$(ps -Ao pid,etime,command | grep -E "^ *[0-9]+ +[^ ]+ +([^ ]*/)?(python[0-9.]*|uv) (run )?bot\.py" || true)'

dry_run=0
[ "${1:-}" = "--dry-run" ] && dry_run=1

# Dry runs print to the terminal. Real runs append to the deploy log.
say() {
  local line
  line="$(date '+%Y-%m-%d %H:%M:%S') $*"
  if [ "$dry_run" = 1 ]; then
    echo "$line"
  else
    echo "$line" >>"$DEPLOY_LOG"
  fi
}

# The Discord notice goes first and decides the exit status. The Clawd Office alert runs either way,
# and its failure only leaves a line in the deploy log.
notify_failure() {
  "$PYTHON" -c '
import sys
from dotenv import load_dotenv
load_dotenv(".env")
discord_error = None
try:
    from utils.discord import send_discord_notification
    send_discord_notification(sys.argv[1], title="Bot auto-deploy failed", success=False)
except BaseException as e:
    discord_error = e
try:
    from utils.alerts import is_configured, send_alert_now
    if send_alert_now("info", "Bot auto-deploy failed", sys.argv[1]):
        print("Clawd Office alert sent")
    elif is_configured():
        print("Clawd Office alert not sent: the board did not accept it", file=sys.stderr)
except BaseException as e:
    print(f"Clawd Office alert failed: {e!r}", file=sys.stderr)
if discord_error is not None:
    raise discord_error
' "$1" >>"$DEPLOY_LOG" 2>&1 || say "discord notice failed"
}

# Prints "20.18.1" for a node that reports v20.18.1, and fails for anything else.
node_version() {
  local v
  v="$("$1" -v 2>/dev/null)" || return 1
  [[ "$v" =~ ^v([0-9]+)\.([0-9]+)\.([0-9]+) ]] || return 1
  echo "${BASH_REMATCH[1]}.${BASH_REMATCH[2]}.${BASH_REMATCH[3]}"
}

# True when dotted version $1 is at least $2. A missing part counts as 0.
version_at_least() {
  local -a a b
  local i
  IFS=. read -ra a <<<"$1"
  IFS=. read -ra b <<<"$2"
  for i in 0 1 2; do
    ((10#${a[i]:-0} > 10#${b[i]:-0})) && return 0
    ((10#${a[i]:-0} < 10#${b[i]:-0})) && return 1
  done
  return 0
}

# Sets NODE and NODE_VERSION to the node that runs the sidecar, or NODE_REFUSAL to why none can.
# COURTBOT_NODE wins when set. Otherwise the newest node on PATH, under nvm, or in Homebrew wins,
# because launchd's PATH finds an old /usr/local/bin/node first on the bot Mac and nothing there
# sets COURTBOT_NODE. Either way the node must meet the engines floor in whatsapp/package.json:
# Baileys crashes at import on an older one.
pick_node() {
  NODE="" NODE_VERSION="" NODE_REFUSAL=""
  NODE_FLOOR="$(sed -nE 's/^[[:space:]]*"node":[[:space:]]*">=([0-9.]+)".*/\1/p' whatsapp/package.json 2>/dev/null | head -n 1)"
  if [ -z "$NODE_FLOOR" ]; then
    NODE_REFUSAL="could not read a node >= floor from the engines field of whatsapp/package.json"
    return
  fi
  local c path v found="" seen=" "
  if [ -n "${COURTBOT_NODE:-}" ]; then
    if ! path="$(command -v "$COURTBOT_NODE" 2>/dev/null)" || ! v="$(node_version "$path")"; then
      NODE_REFUSAL="COURTBOT_NODE=$COURTBOT_NODE is not a working node"
    elif ! version_at_least "$v" "$NODE_FLOOR"; then
      NODE_REFUSAL="COURTBOT_NODE $path is v$v, but whatsapp/package.json needs node >=$NODE_FLOOR"
    else
      NODE="$path" NODE_VERSION="$v"
    fi
    return
  fi
  for c in node "$HOME"/.nvm/versions/node/*/bin/node /opt/homebrew/bin/node /usr/local/bin/node; do
    path="$(command -v "$c" 2>/dev/null)" || continue
    case "$seen" in *" $path "*) continue ;; esac
    seen="$seen$path "
    v="$(node_version "$path")" || continue
    found="$found, $path v$v"
    version_at_least "$v" "$NODE_FLOOR" || continue
    if [ -z "$NODE" ] || version_at_least "$v" "$NODE_VERSION"; then
      NODE="$path" NODE_VERSION="$v"
    fi
  done
  [ -n "$NODE" ] \
    || NODE_REFUSAL="no node >=$NODE_FLOOR for the whatsapp sidecar (found: ${found#, }); install one or set COURTBOT_NODE"
}

wa_health() {
  curl -fsS -m 2 "http://127.0.0.1:$WA_PORT/health" 2>/dev/null
}

# A failure that repeats on every poll posts one notice. The marker holds the
# last failure text, and a successful deploy clears it.
FAILED_MARK="logs/autodeploy.failed"

fail() {
  if [ "$dry_run" = 1 ]; then
    echo "FAILED: $*"
    exit 1
  fi
  if [ "$(cat "$FAILED_MARK" 2>/dev/null)" = "$*" ]; then
    exit 1
  fi
  echo "$*" >"$FAILED_MARK"
  say "FAILED: $*"
  notify_failure "$*"
  exit 1
}

# Everything below runs inside one function. bash reads a script as it runs,
# so the `git pull` below would otherwise rewrite this file under the reader.
main() {
if [ "$dry_run" = 0 ]; then
  if ! mkdir "$LOCK" 2>/dev/null; then
    # A killed run or a reboot leaves the lock behind. Reclaim it when its owner is gone.
    if kill -0 "$(cat "$LOCK/pid" 2>/dev/null)" 2>/dev/null; then
      say "skip: another deploy holds $LOCK"
      exit 0
    fi
    rm -rf "$LOCK"
    mkdir "$LOCK" || exit 0
  fi
  echo $$ >"$LOCK/pid"
  trap 'rm -rf "$LOCK"' EXIT
fi

# Guards run before the fetch. A refusal leaves the checkout alone, so the
# next poll still sees the new commit and retries.
if "$PYTHON" -c '
import sys
from datetime import datetime
from constants import LOCAL_TZ
from utils.roster_loop import QUIET_START, QUIET_END
now = datetime.now(LOCAL_TZ)
sys.exit(0 if QUIET_START <= (now.hour, now.minute) < QUIET_END else 1)
' 2>/dev/null; then
  quiet=1
else
  rc=$?
  # Exit 1 means outside the window. Anything else means the import failed.
  [ "$rc" = 1 ] || { say "refuse: could not read the quiet window"; exit 0; }
  quiet=0
fi

refusal=""
if [ "$quiet" = 1 ]; then
  refusal="inside the booking quiet window"
elif pgrep -f 'court_booking.py' >/dev/null; then
  refusal="a booking run is active"
elif [ -n "$(git status --porcelain)" ]; then
  refusal="working tree is dirty"
fi

git fetch --quiet || { [ "$dry_run" = 1 ] && echo "fetch failed"; say "fetch failed"; exit 0; }
upstream="$(git rev-parse --abbrev-ref '@{u}' 2>/dev/null)" || fail "branch has no upstream"
head="$(git rev-parse HEAD)"
target="$(git rev-parse '@{u}')"

if [ "$dry_run" = 1 ]; then
  echo "branch $(git rev-parse --abbrev-ref HEAD) -> $upstream"
  if [ -n "$refusal" ]; then echo "guard: REFUSE ($refusal)"; else echo "guard: ok"; fi
  pick_node
  if [ -n "$NODE_REFUSAL" ]; then
    echo "sidecar node: REFUSE ($NODE_REFUSAL)"
  else
    echo "sidecar node: $NODE (v$NODE_VERSION, needs >=$NODE_FLOOR)"
  fi
  if [ "$head" = "$target" ]; then
    echo "pending: none"
  else
    echo "pending:"
    git log --format='  %h %s' "$head..$target"
  fi
  exit 0
fi

# A step that failed after the pull leaves this marker. It holds the pre-pull
# commit, then the changed files, so the next poll finishes the deploy.
PENDING="logs/autodeploy.pending"
# The hash of the whatsapp/package-lock.json that npm ci last installed. A mismatch reinstalls even with no new
# commit. That covers the poll that first pulls this step: bash had already read the old body, which has no npm ci.
LOCK_STAMP="logs/whatsapp-lock.sha256"
lock_sum() { shasum -a 256 whatsapp/package-lock.json 2>/dev/null | cut -d' ' -f1; }
lock_stale=0
[ "$(lock_sum)" = "$(cat "$LOCK_STAMP" 2>/dev/null)" ] || lock_stale=1
[ "$head" = "$target" ] && [ ! -f "$PENDING" ] && [ "$lock_stale" = 0 ] && exit 0

if [ -n "$refusal" ]; then
  say "refuse: $refusal (pending ${target:0:7})"
  exit 0
fi

if [ -f "$PENDING" ]; then
  from="$(head -n 1 "$PENDING")"
  changed="$(tail -n +2 "$PENDING")"
else
  from="$head"
  changed="$(git diff --name-only "$head" "$target")"
  git pull --ff-only --quiet || fail "git pull --ff-only failed at ${head:0:7}"
  { echo "$from"; echo "$changed"; } >"$PENDING"
fi
if [ "$lock_stale" = 1 ] && ! echo "$changed" | grep -qx 'whatsapp/package-lock.json'; then
  say "whatsapp/node_modules were not installed from this package-lock.json; reinstalling"
  changed="$changed
whatsapp/package-lock.json"
fi

if echo "$changed" | grep -qx 'requirements.txt'; then
  # A venv that uv built has no pip, so uv installs into it instead.
  if "$PYTHON" -m pip --version >/dev/null 2>&1; then
    installer=("$PYTHON" -m pip install)
  else
    installer=(uv pip install --python "$PYTHON")
  fi
  say "installing requirements.txt with ${installer[*]}"
  "${installer[@]}" -r requirements.txt >>"$DEPLOY_LOG" 2>&1 \
    || fail "${installer[0]##*/} pip install failed after pulling ${target:0:7}; see $DEPLOY_LOG"
fi

if echo "$changed" | grep -q '^whatsapp/'; then
  # Pick the node before stopping the old sidecar, so a refusal leaves it running.
  pick_node
  [ -z "$NODE_REFUSAL" ] || fail "whatsapp sidecar not restarted at ${target:0:7}: $NODE_REFUSAL"
  if echo "$changed" | grep -qxE 'whatsapp/package(-lock)?\.json'; then
    # The npm beside the chosen node, with that node first on PATH, because npm starts through `env node`.
    # This runs before the old sidecar stops, so a failed install leaves it running on the modules it loaded.
    npm_bin="$(dirname "$NODE")/npm"
    [ -x "$npm_bin" ] || fail "whatsapp dependencies not installed at ${target:0:7}: no npm beside $NODE"
    say "npm ci in whatsapp/ with $npm_bin (node v$NODE_VERSION)"
    (cd whatsapp && PATH="$(dirname "$NODE"):$PATH" "$npm_bin" ci --no-audit --no-fund) >>"$DEPLOY_LOG" 2>&1 \
      || fail "npm ci in whatsapp/ failed after pulling ${target:0:7}; see $DEPLOY_LOG"
    lock_sum >"$LOCK_STAMP"
  fi
  tmux kill-session -t "=$WA_SESSION" 2>/dev/null || true
  # The old process can hold the port for a moment, and a check now would read its answer.
  for _ in {1..10}; do wa_health >/dev/null || break; sleep 1; done
  ! wa_health >/dev/null \
    || fail "an old whatsapp sidecar still answers on port $WA_PORT after its tmux session was killed"
  tmux new-session -d -s "$WA_SESSION" \
    "cd $REPO/whatsapp && '$NODE' server.js 2>&1 | tee -a ../$WA_LOGFILE" \
    || fail "whatsapp sidecar restart failed after pulling ${target:0:7}"
  # The session ends when node exits. A sidecar that is up answers /health within a few seconds.
  wa_up=""
  for _ in {1..30}; do
    tmux has-session -t "=$WA_SESSION" 2>/dev/null \
      || fail "whatsapp sidecar exited right after restart at ${target:0:7} under node v$NODE_VERSION; see $WA_LOGFILE"
    wa_up="$(wa_health)" && break
    sleep 1
  done
  [ -n "$wa_up" ] \
    || fail "whatsapp sidecar did not answer /health within 30s of restart at ${target:0:7}; see $WA_LOGFILE"
  say "whatsapp sidecar restarted with $NODE (v$NODE_VERSION): $wa_up"
fi

# The restart is not retried: a bot that fails to come up stays down.
rm -f "$PENDING"
# Same stop and start steps as `remote.sh restart`.
tmux kill-session -t "=$SESSION" 2>/dev/null || true
eval "$BOT_PS_CMD"
if [ -n "$out" ]; then
  echo "$out" | awk '{print $1}' | while read -r p; do [ -n "$p" ] && kill "$p" || true; done
  sleep 2
fi
eval "$BOT_PS_CMD"
[ -z "$out" ] || fail "old bot.py would not stop: $out"

tmux new-session -d -s "$SESSION" \
  "cd $REPO && $PYTHON bot.py 2>&1 | tee -a $LOGFILE" \
  || fail "tmux could not start the bot after pulling ${target:0:7}"

sleep 30
eval "$BOT_PS_CMD"
[ -n "$out" ] || fail "bot.py is not running 30s after restart at ${target:0:7}"

rm -f "$FAILED_MARK" "$PENDING"
say "deployed ${from:0:7} -> ${target:0:7}: $(git log -1 --format=%s)"
}

main "$@"
exit
