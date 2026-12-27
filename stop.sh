#!/usr/bin/env bash
# Stop Overseer Media Bot.
cd /workspace/discord-media-bot || exit 1
pids=""
[ -f bot.pid ] && pids="$(cat bot.pid)"
pids="$pids $(pgrep -f "/workspace/discord-media-bot/.venv/bin/python /workspace/discord-media-bot/bot.py")"
stopped=0
for p in $pids; do
  if kill -0 "$p" 2>/dev/null; then kill "$p" && stopped=1; fi
done
sleep 2
for p in $pids; do kill -0 "$p" 2>/dev/null && kill -9 "$p"; done
rm -f bot.pid
[ "$stopped" = 1 ] && echo "Stopped Overseer Media Bot" || echo "Overseer Media Bot was not running"
