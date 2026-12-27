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
- `/search` — Search and post images, GIFs, or videos. Image and GIF searches query the general providers plus DeviantArt, Rule34, Gelbooru, Danbooru, e621, Yande.re, Konachan, Safebooru, Xbooru, Realbooru, TBIB, and HypnoHub; video searches query Rule34, Rule34Video, Gelbooru, Danbooru, e621, Xbooru, Realbooru, HypnoHub, PMVHaven, and YouTube and upload the downloaded files. Failed optional sources are skipped and reported in a compact summary. Optional `type` (`Images`, `GIFs`, or `Videos`) and `count` (1–20).

Rule34 and Gelbooru require API credentials. Set `RULE34_API_KEY` and `RULE34_USER_ID`, and `GELBOORU_API_KEY` and `GELBOORU_USER_ID`, in `.env` to enable those sources.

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
