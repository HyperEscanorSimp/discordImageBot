#!/usr/bin/env bash
# Start Overseer Media Bot detached. Safe to run twice (won't start a second copy).
cd /workspace/discord-media-bot || exit 1
if [ -f bot.pid ] && kill -0 "$(cat bot.pid)" 2>/dev/null; then
  echo "Already running (PID $(cat bot.pid))"; exit 0
fi
existing=$(pgrep -f "/workspace/discord-media-bot/.venv/bin/python /workspace/discord-media-bot/bot.py" | head -1)
if [ -n "$existing" ]; then
  echo "$existing" > bot.pid; echo "Already running (PID $existing)"; exit 0
fi
setsid nohup /workspace/discord-media-bot/.venv/bin/python /workspace/discord-media-bot/bot.py > /workspace/discord-media-bot/bot.log 2>&1 < /dev/null &
echo $! > bot.pid
echo "Started Overseer Media Bot (PID $(cat bot.pid))"
