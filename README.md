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
- `/search` — Search and post SFW images, GIFs, or videos. Image and GIF searches query DuckDuckGo/Bing through `ddgs`, Bing, Wikimedia Commons, and DeviantArt, plus Tenor for GIFs. Video searches query YouTube and upload the downloaded files. Searches use safe search and skip NSFW results. Failed sources are skipped and reported in a compact summary. Optional `type` (`Images`, `GIFs`, or `Videos`) and `count` (1–20).

## Automatic checks and updates

These scripts run without an AI in the loop. You can inspect and run them yourself.

- `check_bot.py` — Standalone validator for `bot.py` (optional path argument, default `./bot.py`). It checks Python syntax and rejects hardcoded Discord tokens or secret literals. Exit code `0` means pass.

```bash
python3 check_bot.py bot.py
```

- `auto_update.sh` — Polls `refs/heads/main` on GitHub with `git ls-remote` every `POLL_INTERVAL` seconds (default `60`). When `main` moves, it downloads `bot.py` (and `requirements.txt` if present), runs the local `check_bot.py`, and deploys only if the check passes. Failed checks are logged to `auto_update.log` and the running bot is left unchanged. The updater never overwrites `.env`, `posted.db`, `start.sh`, `stop.sh`, or `check_bot.py`.

```bash
./auto_update.sh
POLL_INTERVAL=120 ./auto_update.sh
```

- `.github/workflows/check.yml` — GitHub Actions workflow that runs `python3 check_bot.py bot.py` and the offline search tests in `test_search.py` on every push to `main` and on every pull request.
