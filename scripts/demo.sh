#!/usr/bin/env bash
# One command to start the LifeBoat platform on this machine: local validator (when available),
# control plane and terminal. Usage and modes: DEMO.md.
#
#   scripts/demo.sh            start everything, stay in the foreground, Ctrl-C stops it all
#   scripts/demo.sh --offline  never start a chain; settlement is the labelled simulated ledger
#   scripts/demo.sh --check    start, verify every service answers, then stop (exit 0 = healthy)
#
# Nothing here is paid, and nothing leaves loopback. Tokens and keys are generated per start
# under var/demo/ (git-ignored) and are never printed in full or written to the repository.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

MODE="${LIFEBOAT_CHAIN_MODE:-auto}"   # auto | offline | local-validator | devnet
CHECK=0
for arg in "$@"; do
  case "$arg" in
    --offline) MODE=offline ;;
    --check) CHECK=1 ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $arg (see --help)" >&2; exit 2 ;;
  esac
done

VENV="${VENV:-.venv}"
STATE="${LIFEBOAT_DEMO_STATE:-$ROOT/var/demo}"   # the tests point this elsewhere so they never touch a rehearsal
LOGS="$STATE/logs"
API_PORT=8000   # fixed: the terminal's /api proxy (apps/web/vite.config.ts) targets this port
WEB_PORT=5173
RPC_PORT="${LIFEBOAT_RPC_PORT:-8899}"
SOLANA_BIN="$HOME/.local/share/solana/install/active_release/bin"
[ -d "$SOLANA_BIN" ] && PATH="$SOLANA_BIN:$PATH"
PROGRAM_SO="$ROOT/target/deploy/lifeboat_escrow.so"

say() { printf '%s\n' "$*"; }
die() { printf 'demo: %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "$1 is required: $2"; }

PIDS=()
stop_all() {
  trap - EXIT INT TERM
  for pid in "${PIDS[@]:-}"; do
    [ -n "$pid" ] && kill "$pid" 2>/dev/null || true
  done
  # A service that ignores TERM is killed after 10 s, so stopping never hangs.
  for _ in $(seq 1 40); do
    local alive=0
    for pid in "${PIDS[@]:-}"; do
      [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && alive=1
    done
    [ "$alive" = 0 ] && break
    sleep 0.25
  done
  for pid in "${PIDS[@]:-}"; do
    [ -n "$pid" ] && kill -9 "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap stop_all EXIT
trap 'exit 130' INT TERM

port_free() { ! (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

wait_for() { # name, pid, log, command...
  local name="$1" pid="$2" log="$3"; shift 3
  for _ in $(seq 1 240); do
    if "$@" >/dev/null 2>&1; then return 0; fi
    if ! kill -0 "$pid" 2>/dev/null; then
      tail -n 20 "$log" >&2 || true
      die "$name exited during start; full log: $log"
    fi
    sleep 0.25
  done
  tail -n 20 "$log" >&2 || true
  die "$name did not answer within 60 s; full log: $log"
}

# --- prerequisites -------------------------------------------------------------------------
need python3 "Python 3.10 or later"
need node "Node 22.18 or later (apps/web)"
need npm "ships with Node"
need curl "used for health checks"
for port in "$API_PORT" "$WEB_PORT"; do
  port_free "$port" || die "port $port is in use; stop the process using it (an earlier demo?) and retry"
done

if [ ! -x "$VENV/bin/python" ]; then
  say "Installing Python dependencies into $VENV (first start only)"
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q -U pip
fi
PY="$VENV/bin/python"
EXTRAS="dev"
grep -q '^chain *=' pyproject.toml && EXTRAS="dev,chain"
"$PY" -c 'import lifeboat_control, uvicorn' 2>/dev/null || "$VENV/bin/pip" install -q -e ".[$EXTRAS]"
if [ ! -d apps/web/node_modules ]; then
  say "Installing terminal dependencies (first start only)"
  (cd apps/web && npm ci --no-audit --no-fund >/dev/null)
fi

# Each start wipes its state directory's database, logs, ledger and key, so only a directory this
# script created (it leaves a marker) or an empty one is accepted: never a directory holding other data.
MARKER="$STATE/.lifeboat-demo-state"
if [ "$STATE" != "$ROOT/var/demo" ] && [ -d "$STATE" ] && [ ! -e "$MARKER" ] && [ -n "$(ls -A "$STATE")" ]; then
  die "LIFEBOAT_DEMO_STATE=$STATE is not empty and was not created by this script; refusing to delete from it"
fi
mkdir -p "$LOGS"
: >"$MARKER"
chmod 700 "$STATE"
rm -f "$STATE/lifeboat.sqlite3"* "$LOGS"/*.log

# --- chain mode ----------------------------------------------------------------------------
rpc() { # method, params (JSON)
  curl -fsS --max-time 10 -X POST -H 'content-type: application/json' \
    -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"$1\",\"params\":$2}" "$LIFEBOAT_RPC_URL"
}
chain_unavailable() {
  [ -d programs/lifeboat_escrow ] || { echo "this checkout has no escrow programme"; return; }
  command -v solana-test-validator >/dev/null 2>&1 || { echo "solana-test-validator is not installed"; return; }
  [ -f "$PROGRAM_SO" ] || { echo "the escrow programme is not built (make build-chain)"; return; }
  "$PY" -c 'import lifeboat_chain' 2>/dev/null || { echo "the chain client is not installed (pip install -e .[chain])"; return; }
}
case "$MODE" in
  auto)
    reason="$(chain_unavailable)"
    if [ -z "$reason" ]; then MODE=local-validator; else MODE=offline; OFFLINE_REASON="$reason"; fi ;;
  local-validator)
    reason="$(chain_unavailable)"
    [ -z "$reason" ] || die "LIFEBOAT_CHAIN_MODE=local-validator but $reason" ;;
  devnet)
    [ -n "${LIFEBOAT_RPC_URL:-}" ] && [ -n "${LIFEBOAT_PROGRAM_ID:-}" ] && [ -n "${LIFEBOAT_PAYER_KEYPAIR:-}" ] \
      || die "devnet needs LIFEBOAT_RPC_URL, LIFEBOAT_PROGRAM_ID and LIFEBOAT_PAYER_KEYPAIR (DEMO.md, Devnet)"
    [ -f "$LIFEBOAT_PAYER_KEYPAIR" ] || die "LIFEBOAT_PAYER_KEYPAIR does not name a file"
    rpc getHealth '[]' | grep -q '"result":"ok"' || die "the RPC endpoint $LIFEBOAT_RPC_URL did not answer healthy"
    rpc getAccountInfo "[\"$LIFEBOAT_PROGRAM_ID\",{\"encoding\":\"base64\",\"dataSlice\":{\"offset\":0,\"length\":0}}]" \
      | grep -q '"executable":true' || die "no executable programme $LIFEBOAT_PROGRAM_ID at $LIFEBOAT_RPC_URL"
    LIFEBOAT_NETWORK_ID="${LIFEBOAT_NETWORK_ID:-1}" ;;
  offline) OFFLINE_REASON="${OFFLINE_REASON:-requested}" ;;
  *) die "LIFEBOAT_CHAIN_MODE must be auto, offline, local-validator or devnet" ;;
esac

if [ "$MODE" = local-validator ]; then
  port_free "$RPC_PORT" || die "port $RPC_PORT is in use; stop the other validator and retry"
  need solana-keygen "part of the Solana CLI"
  # The validator defaults to ports from 8000 up, which is the control plane's port; it is moved to 18000-18040.
  # Throwaway key: the validator's genesis funds it with SOL and it is the programme's upgrade authority.
  rm -f "$STATE/payer.json"
  solana-keygen new --no-bip39-passphrase --silent --force -o "$STATE/payer.json" >/dev/null
  chmod 600 "$STATE/payer.json"
  PAYER="$(solana-keygen pubkey "$STATE/payer.json")"
  LIFEBOAT_PROGRAM_ID="$("$PY" -c 'from lifeboat_chain.instructions import PROGRAM_ID; print(PROGRAM_ID)')"
  LIFEBOAT_RPC_URL="http://127.0.0.1:$RPC_PORT"
  LIFEBOAT_PAYER_KEYPAIR="$STATE/payer.json"
  LIFEBOAT_NETWORK_ID=0
  solana-test-validator --ledger "$STATE/ledger" --reset --quiet --bind-address 127.0.0.1 \
    --rpc-port "$RPC_PORT" --gossip-port 18000 --dynamic-port-range 18001-18040 --mint "$PAYER" \
    --upgradeable-program "$LIFEBOAT_PROGRAM_ID" "$PROGRAM_SO" "$PAYER" >"$LOGS/validator.log" 2>&1 &
  PIDS+=($!)
  validator_healthy() { rpc getHealth '[]' | grep -q '"result":"ok"'; }
  wait_for "local validator" $! "$LOGS/validator.log" validator_healthy
fi
export LIFEBOAT_CHAIN_MODE="$MODE"
export LIFEBOAT_DEMO_OPERATOR="${LIFEBOAT_DEMO_OPERATOR:-1}"
if [ "$MODE" != offline ]; then
  export LIFEBOAT_RPC_URL LIFEBOAT_PROGRAM_ID LIFEBOAT_PAYER_KEYPAIR LIFEBOAT_NETWORK_ID
  # Temporary: the name the chain client read before it was aligned to LIFEBOAT_PROGRAM_ID.
  export LIFEBOAT_ESCROW_PROGRAM_ID="$LIFEBOAT_PROGRAM_ID"
fi

# --- control plane -------------------------------------------------------------------------
umask 077
"$PY" -c 'import secrets; print(secrets.token_urlsafe(32))' >"$STATE/api-token"
"$PY" -c 'import secrets; print(secrets.token_urlsafe(32))' >"$STATE/ui-token"
LIFEBOAT_API_TOKEN="$(cat "$STATE/api-token")" LIFEBOAT_UI_TOKEN="$(cat "$STATE/ui-token")" \
  LIFEBOAT_DB="$STATE/lifeboat.sqlite3" LIFEBOAT_HOST=127.0.0.1 LIFEBOAT_PORT="$API_PORT" \
  "$PY" -m lifeboat_control >"$LOGS/control.log" 2>&1 &
CONTROL_PID=$!
PIDS+=("$CONTROL_PID")
wait_for "control plane" "$CONTROL_PID" "$LOGS/control.log" curl -fsS "http://127.0.0.1:$API_PORT/health"

# --- terminal ------------------------------------------------------------------------------
# Vite is started directly, not through npm, so that stopping this script stops it too.
(cd apps/web && exec node_modules/.bin/vite --host 127.0.0.1 --port "$WEB_PORT") >"$LOGS/web.log" 2>&1 &
WEB_PID=$!
PIDS+=("$WEB_PID")
wait_for "terminal" "$WEB_PID" "$LOGS/web.log" curl -fsS "http://127.0.0.1:$WEB_PORT/"
# The terminal reaches the control plane only through its own same-origin proxy.
wait_for "terminal proxy" "$WEB_PID" "$LOGS/web.log" curl -fsS "http://127.0.0.1:$WEB_PORT/api/health"

say ""
say "LifeBoat is running (commit $(git rev-parse --short HEAD 2>/dev/null || echo unknown))"
say "  Terminal       http://127.0.0.1:$WEB_PORT"
say "  Control plane  http://127.0.0.1:$API_PORT/health"
# What settles is what the control plane reports, never what this script started.
# The raw answer is kept in the state directory so the banner can be checked against it.
curl -fsS "http://127.0.0.1:$API_PORT/health" >"$STATE/health.json" 2>/dev/null || : >"$STATE/health.json"
SETTLEMENT="$("$PY" -c 'import json,sys; print(json.load(sys.stdin).get("settlement_mode") or "unknown")' <"$STATE/health.json" 2>/dev/null || echo unknown)"
case "$MODE" in
  local-validator) say "  Chain          LOCAL VALIDATOR running at $LIFEBOAT_RPC_URL, programme $LIFEBOAT_PROGRAM_ID (throwaway ledger, not Devnet)"
                   EXPECTED=local_validator ;;
  devnet)          say "  Chain          DEVNET reachable at $LIFEBOAT_RPC_URL, programme $LIFEBOAT_PROGRAM_ID"
                   EXPECTED=devnet ;;
  offline)         say "  Chain          OFFLINE CONTINGENCY: no chain is running ($OFFLINE_REASON)."
                   EXPECTED=simulated ;;
esac
if [ "$SETTLEMENT" = simulated ]; then
  say "  Settlement     SIMULATED: the control plane reports settlement_mode=simulated."
  [ "$MODE" = offline ] || say "                 The control plane is NOT connected to the chain above; a run creates no transaction."
  say "                 Any ledger is the control plane's own arithmetic; no transaction exists."
elif [ "$SETTLEMENT" = "$EXPECTED" ]; then
  say "  Settlement     the control plane reports settlement_mode=$SETTLEMENT"
else
  say "  Settlement     MISMATCH: the control plane reports settlement_mode=$SETTLEMENT, this script expected $EXPECTED."
  say "                 Treat settlement as unverified."
fi
say "  Operator token $STATE/api-token   (terminal token: $STATE/ui-token)"
say "  Logs           $LOGS/"
say ""

if [ "$CHECK" = 1 ]; then
  say "check: all services answered; stopping"
  exit 0
fi
say "Ctrl-C stops everything. Next step: DEMO.md, 'Run the demonstration'."
# Stop everything as soon as any one service dies, so a half-running platform is never left up.
# Polls rather than `wait -n`, which macOS's system Bash (3.2) does not have.
while :; do
  for pid in "${PIDS[@]}"; do
    kill -0 "$pid" 2>/dev/null || { say "a service stopped unexpectedly; see $LOGS/"; exit 1; }
  done
  sleep 1
done
