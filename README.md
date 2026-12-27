# Overseer Discord Media Bot

Discord bot for posting images, GIFs, and webpage screenshots. Slash commands are restricted to `ALLOWED_USER_ID`.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and fill in your Discord bot token, application ID, guild ID, and allowed user ID. Then start the bot:

```bash
python bot.py
```

`start.sh` and `stop.sh` can also run the bot in the background.

## Slash commands

- `/grab` — Grab image(s) from a webpage, direct image, or YouTube URL. Optional `count` and YouTube `timestamp`.
- `/screenshot` — Screenshot a public webpage. Optional `full_page` captures the full scrollable page.
- `/search` — Search and post SFW images or GIFs. Optional `type` (`Images` or `GIFs`) and `count`.
