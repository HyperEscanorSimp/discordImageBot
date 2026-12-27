#!/usr/bin/env bash
# Poll GitHub main and deploy bot.py only when the local check_bot.py accepts it.
# Does not use the GitHub API. Never overwrites .env, posted.db, start.sh,
# stop.sh, or check_bot.py.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

REMOTE_URL="${REMOTE_URL:-https://github.com/HyperEscanorSimp/discordImageBot.git}"
RAW_BASE="${RAW_BASE:-https://raw.githubusercontent.com/HyperEscanorSimp/discordImageBot}"
POLL_INTERVAL="${POLL_INTERVAL:-60}"
LOG_FILE="${LOG_FILE:-$ROOT/auto_update.log}"
STATE_FILE="${STATE_FILE:-$ROOT/.auto_update_state}"
CHECKER="$ROOT/check_bot.py"

log() {
  local line
  line="$(date -u '+%Y-%m-%dT%H:%M:%SZ') $*"
  printf '%s\n' "$line" | tee -a "$LOG_FILE"
}

remote_main_sha() {
  git ls-remote "$REMOTE_URL" refs/heads/main | awk '{print $1}'
}

read_state() {
  LAST_SEEN=""
  LAST_DEPLOYED=""
  if [ -f "$STATE_FILE" ]; then
    # shellcheck disable=SC1090
    . "$STATE_FILE"
  fi
}

write_state() {
  cat > "$STATE_FILE" <<EOF
LAST_SEEN=$1
LAST_DEPLOYED=$2
EOF
}

download_to() {
  local url="$1"
  local dest="$2"
  curl -fsSL --retry 3 --retry-delay 2 "$url" -o "$dest"
}

install_requirements() {
  local req="$1"
  if [ -x "$ROOT/.venv/bin/pip" ]; then
    "$ROOT/.venv/bin/pip" install -r "$req"
  elif command -v pip3 >/dev/null 2>&1; then
    pip3 install -r "$req"
  else
    python3 -m pip install -r "$req"
  fi
}

deploy_sha() {
  local sha="$1"
  local tmp
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/discord-bot-update.XXXXXX")"
  # Always clean the temp download dir.
  trap 'rm -rf "$tmp"' RETURN

  if ! download_to "$RAW_BASE/$sha/bot.py" "$tmp/bot.py"; then
    log "REJECTED $sha: failed to download bot.py"
    return 1
  fi

  local have_requirements=0
  if download_to "$RAW_BASE/$sha/requirements.txt" "$tmp/requirements.txt"; then
    have_requirements=1
  fi

  local check_output check_status
  set +e
  check_output="$(python3 "$CHECKER" "$tmp/bot.py" 2>&1)"
  check_status=$?
  set -e
  printf '%s\n' "$check_output" >> "$LOG_FILE"

  if [ "$check_status" -ne 0 ]; then
    log "REJECTED $sha: check_bot.py failed"
    printf '%s\n' "$check_output"
    return 1
  fi

  cp "$tmp/bot.py" "$ROOT/bot.py"
  chmod +x "$ROOT/bot.py" || true

  if [ "$have_requirements" -eq 1 ]; then
    if [ ! -f "$ROOT/requirements.txt" ] || ! cmp -s "$tmp/requirements.txt" "$ROOT/requirements.txt"; then
      cp "$tmp/requirements.txt" "$ROOT/requirements.txt"
      if ! install_requirements "$ROOT/requirements.txt"; then
        log "WARNING $sha: bot.py deployed but requirements install failed"
      fi
    fi
  fi

  # stop.sh exits 1 when the bot was not running; still start afterwards.
  set +e
  ./stop.sh && ./start.sh
  restart_status=$?
  if [ "$restart_status" -ne 0 ]; then
    ./stop.sh >/dev/null 2>&1
    ./start.sh
    restart_status=$?
  fi
  set -e
  if [ "$restart_status" -ne 0 ]; then
    log "WARNING $sha: bot.py deployed but restart via ./stop.sh && ./start.sh failed"
  fi

  log "DEPLOYED $sha"
  return 0
}

if [ ! -f "$CHECKER" ]; then
  echo "check_bot.py is missing at $CHECKER" >&2
  exit 1
fi

if ! command -v git >/dev/null 2>&1; then
  echo "git is required for git ls-remote polling" >&2
  exit 1
fi

if ! command -v curl >/dev/null 2>&1; then
  echo "curl is required to download bot.py from GitHub" >&2
  exit 1
fi

log "auto_update started; polling $REMOTE_URL refs/heads/main every ${POLL_INTERVAL}s"

while true; do
  sha="$(remote_main_sha || true)"
  if [ -z "$sha" ]; then
    log "WARN could not read refs/heads/main from $REMOTE_URL"
    sleep "$POLL_INTERVAL"
    continue
  fi

  read_state
  if [ -z "${LAST_SEEN}" ]; then
    write_state "$sha" "${LAST_DEPLOYED}"
    log "watching main at $sha (no deploy on first poll)"
    sleep "$POLL_INTERVAL"
    continue
  fi

  if [ "$sha" = "$LAST_SEEN" ]; then
    sleep "$POLL_INTERVAL"
    continue
  fi

  log "main moved ${LAST_SEEN} -> $sha"
  if deploy_sha "$sha"; then
    write_state "$sha" "$sha"
  else
    write_state "$sha" "${LAST_DEPLOYED}"
  fi

  sleep "$POLL_INTERVAL"
done
