#!/usr/bin/env python3
"""Overseer Media Bot: /grab, /screenshot, /search for Global Hangout.

Restricted to ALLOWED_USER_ID (overseer_indy). Per-channel dedupe in posted.db.
"""
from __future__ import annotations

import asyncio
import hashlib
import html as html_lib
import io
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Optional
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp
import discord
from bs4 import BeautifulSoup
from discord import app_commands
from dotenv import load_dotenv
from PIL import Image

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
APP_ID = int(os.environ.get("DISCORD_APPLICATION_ID", "0") or 0)
GUILD_ID = int(os.environ.get("DISCORD_GUILD_ID", "0") or 0)
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "0") or 0)
DB_PATH = BASE_DIR / "posted.db"
CHROME_BIN = "/opt/google/chrome-157/chrome"
CHROME_PROFILE = BASE_DIR / "chrome-profile"
EGRESS_PROXY = os.environ.get("EGRESS_PROXY", "http://127.0.0.1:8791")

MAX_BYTES = 8 * 1024 * 1024  # skip files > 8 MB
BATCH = 10
BATCH_PAUSE = 1.2
HISTORY_SCAN_LIMIT = 200
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
DENIED = "This bot is restricted to the Overseer account."

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("overseer-media-bot")
logging.getLogger("discord").setLevel(logging.INFO)

GUILD = discord.Object(id=GUILD_ID)

# ---------------------------------------------------------------- dedupe DB

class PostedDB:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(str(path))
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS posted_media(
                   channel_id TEXT, norm_url TEXT, sha256 TEXT, created_at INTEGER)"""
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_posted_url ON posted_media(channel_id, norm_url)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_posted_sha ON posted_media(channel_id, sha256)")
        self.conn.commit()

    def has_url(self, channel_id, norm: str) -> bool:
        if not norm:
            return False
        cur = self.conn.execute(
            "SELECT 1 FROM posted_media WHERE channel_id=? AND norm_url=? LIMIT 1", (str(channel_id), norm)
        )
        return cur.fetchone() is not None

    def has_sha(self, channel_id, sha: str) -> bool:
        if not sha:
            return False
        cur = self.conn.execute(
            "SELECT 1 FROM posted_media WHERE channel_id=? AND sha256=? LIMIT 1", (str(channel_id), sha)
        )
        return cur.fetchone() is not None

    def add(self, channel_id, norm: Optional[str], sha: Optional[str]) -> None:
        self.conn.execute(
            "INSERT INTO posted_media(channel_id, norm_url, sha256, created_at) VALUES (?,?,?,?)",
            (str(channel_id), norm, sha, int(time.time())),
        )
        self.conn.commit()


TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid"}
DISCORD_CDN_HOSTS = ("cdn.discordapp.com", "media.discordapp.net")


def normalize_url(url: str) -> str:
    try:
        p = urlsplit(url.strip())
    except Exception:
        return url.strip()
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    if p.port and p.port not in (80, 443):
        host = f"{host}:{p.port}"
    path = p.path or "/"
    query = p.query
    if host in DISCORD_CDN_HOSTS:
        # Discord attachment URLs carry expiring signature params; the path is stable.
        query = ""
    elif query:
        kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k.lower() not in TRACKING_PARAMS]
        query = urlencode(kept)
    if scheme in ("http", "https"):
        scheme = "https"
    return urlunsplit((scheme, host, path, query, ""))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


db = PostedDB(DB_PATH)
scanned_channels: set[int] = set()
channel_locks: dict[int, asyncio.Lock] = {}


def lock_for(channel_id: int) -> asyncio.Lock:
    if channel_id not in channel_locks:
        channel_locks[channel_id] = asyncio.Lock()
    return channel_locks[channel_id]

# ---------------------------------------------------------------- SSRF safety

BLOCKED_HOSTS = {"localhost", "metadata", "metadata.google.internal", "metadata.goog"}
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp")


class UnsafeURL(Exception):
    pass


def _ip_blocked(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip in ipaddress.ip_network("198.18.0.0/15"):
        # This box's DNS resolver maps public names into 198.18.0.0/15 (benchmark range).
        return False
    return (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
        or (isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"))
    )


async def assert_safe_url(url: str) -> None:
    try:
        p = urlsplit(url.strip())
    except Exception:
        raise UnsafeURL("Invalid URL.")
    if p.scheme.lower() not in ("http", "https"):
        raise UnsafeURL("Only http:// and https:// URLs are allowed.")
    host = (p.hostname or "").strip(".").lower()
    if not host:
        raise UnsafeURL("URL has no host.")
    if p.username or p.password:
        raise UnsafeURL("URLs with credentials are not allowed.")
    if host in BLOCKED_HOSTS or host.endswith(BLOCKED_SUFFIXES):
        raise UnsafeURL("Local or internal hosts are not allowed.")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _ip_blocked(literal) or literal in ipaddress.ip_network("198.18.0.0/15"):
            raise UnsafeURL("Private, loopback, link-local or metadata addresses are not allowed.")
        return
    # numeric tricks like decimal IPs
    if re.fullmatch(r"(0x[0-9a-f]+|\d+)", host):
        raise UnsafeURL("Numeric host forms are not allowed.")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, p.port or (443 if p.scheme == "https" else 80),
                                                             type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise UnsafeURL("Could not resolve host.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if _ip_blocked(ip):
            raise UnsafeURL("Host resolves to a private, loopback, link-local or metadata address.")

# ---------------------------------------------------------------- HTTP helpers

_session: Optional[aiohttp.ClientSession] = None


async def session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=40, connect=15),
            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
        )
    return _session


async def safe_fetch(url: str, max_bytes: int = MAX_BYTES, max_redirects: int = 6,
                     referer: Optional[str] = None) -> tuple[bytes, str, str]:
    """Fetch with SSRF checks on every redirect. Returns (bytes, content_type, final_url)."""
    s = await session()
    current = url
    headers = {"Referer": referer} if referer else {}
    for _ in range(max_redirects + 1):
        await assert_safe_url(current)
        async with s.get(current, allow_redirects=False, headers=headers) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                if not loc:
                    raise RuntimeError("Redirect without Location")
                current = urljoin(current, loc)
                continue
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            clen = resp.headers.get("Content-Length")
            if clen and clen.isdigit() and int(clen) > max_bytes:
                raise ValueError("too_large")
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError("too_large")
            return bytes(buf), (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower(), str(resp.url)
    raise RuntimeError("Too many redirects")


IMAGE_FORMATS = {"JPEG": "jpg", "PNG": "png", "GIF": "gif", "WEBP": "webp", "BMP": "bmp"}


def inspect_image(data: bytes) -> Optional[dict]:
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = im.format
            w, h = im.size
            frames = getattr(im, "n_frames", 1)
            im.verify()
        if fmt not in IMAGE_FORMATS:
            return None
        return {"format": fmt, "ext": IMAGE_FORMATS[fmt], "width": w, "height": h, "frames": frames}
    except Exception:
        return None

# ---------------------------------------------------------------- media pipeline

@dataclass
class Media:
    data: bytes
    filename: str
    norm_url: str
    sha: str


class Poster:
    """Collects unique media for one channel and posts in batches of <= 10 attachments."""

    def __init__(self, interaction: discord.Interaction, target: int, kind: str):
        self.interaction = interaction
        self.channel = interaction.channel
        self.channel_id = interaction.channel_id
        self.target = target
        self.kind = kind  # "image", "GIF", "screenshot"
        self.posted = 0
        self.duplicates = 0
        self.skipped_bad = 0
        self.batch: list[Media] = []
        self.seen_sha: set[str] = set()
        self.seen_url: set[str] = set()
        self.messages_sent = 0
        self.notes: list[str] = []

    @property
    def done(self) -> bool:
        return self.posted + len(self.batch) >= self.target

    async def consider_url(self, url: str, require_gif: bool = False, filter_small: bool = False,
                           referer: Optional[str] = None) -> bool:
        if self.done:
            return False
        norm = normalize_url(url)
        if norm in self.seen_url:
            return False
        self.seen_url.add(norm)
        if db.has_url(self.channel_id, norm):
            self.duplicates += 1
            return False
        try:
            data, ctype, final = await safe_fetch(url, referer=referer)
        except ValueError:
            self.skipped_bad += 1
            return False
        except Exception as e:
            log.info("download failed %s: %s", url[:120], e)
            self.skipped_bad += 1
            return False
        final_norm = normalize_url(final)
        if final_norm != norm and db.has_url(self.channel_id, final_norm):
            self.duplicates += 1
            return False
        return await self.consider_bytes(data, norm, require_gif=require_gif, filter_small=filter_small,
                                         extra_norm=final_norm)

    async def consider_bytes(self, data: bytes, norm: str, require_gif: bool = False, filter_small: bool = False,
                             extra_norm: Optional[str] = None, filename_prefix: str = "media") -> bool:
        if self.done:
            return False
        if len(data) > MAX_BYTES:
            self.skipped_bad += 1
            return False
        info = inspect_image(data)
        if not info:
            self.skipped_bad += 1
            return False
        if require_gif and info["format"] != "GIF":
            self.skipped_bad += 1
            return False
        if filter_small and (info["width"] < 120 or info["height"] < 120 or len(data) < 4096):
            self.skipped_bad += 1
            return False
        sha = sha256_bytes(data)
        if sha in self.seen_sha:
            self.duplicates += 1
            return False
        self.seen_sha.add(sha)
        if db.has_sha(self.channel_id, sha):
            self.duplicates += 1
            if norm:
                db.add(self.channel_id, norm, sha)  # remember this URL maps to already-posted content
            return False
        idx = self.posted + len(self.batch) + 1
        self.batch.append(Media(data, f"{filename_prefix}_{idx}.{info['ext']}", norm, sha))
        if extra_norm and extra_norm != norm:
            self.seen_url.add(extra_norm)
            self._extra = getattr(self, "_extra", {})
            self._extra[sha] = extra_norm
        if len(self.batch) >= BATCH:
            await self.flush()
        return True

    async def flush(self) -> None:
        if not self.batch:
            return
        batch, self.batch = self.batch, []
        files = [discord.File(io.BytesIO(m.data), filename=m.filename) for m in batch]
        if self.messages_sent:
            await asyncio.sleep(BATCH_PAUSE)
        if self.messages_sent == 0:
            await self.interaction.followup.send(files=files)
        else:
            await self.channel.send(files=files)
        self.messages_sent += 1
        extra = getattr(self, "_extra", {})
        for m in batch:
            db.add(self.channel_id, m.norm_url, m.sha)
            if m.sha in extra:
                db.add(self.channel_id, extra[m.sha], m.sha)
        self.posted += len(batch)

    def summary(self) -> str:
        label = self.kind if self.posted == 1 else (self.kind + "s" if self.kind != "GIF" else "GIFs")
        parts = [f"Posted {self.posted} {label}."]
        if self.posted < self.target:
            parts.append(f"Requested {self.target}; ran out of usable unique results.")
        if self.duplicates:
            parts.append(f"Skipped {self.duplicates} duplicate{'s' if self.duplicates != 1 else ''} already in this channel.")
        parts.extend(self.notes)
        return " ".join(parts)


IMG_URL_RE = re.compile(r"https?://[^\s<>\"']+\.(?:png|jpe?g|gif|webp|bmp)(?:\?[^\s<>\"']*)?", re.I)


async def scan_channel_history(channel, channel_id: int) -> None:
    if channel_id in scanned_channels:
        return
    scanned_channels.add(channel_id)
    if channel is None or not hasattr(channel, "history"):
        return
    count = 0
    to_hash: list[tuple[str, int]] = []
    try:
        async for msg in channel.history(limit=HISTORY_SCAN_LIMIT):
            count += 1
            for att in msg.attachments:
                norm = normalize_url(att.url)
                if not db.has_url(channel_id, norm):
                    db.add(channel_id, norm, None)
                if (att.size or 0) <= MAX_BYTES and (att.content_type or "").startswith("image/"):
                    to_hash.append((att.url, channel_id))
                elif att.filename and re.search(r"\.(png|jpe?g|gif|webp|bmp)$", att.filename, re.I) and (att.size or 0) <= MAX_BYTES:
                    to_hash.append((att.url, channel_id))
            for emb in msg.embeds:
                for media in (emb.image, emb.thumbnail):
                    for u in (getattr(media, "url", None), getattr(media, "proxy_url", None)):
                        if u:
                            n = normalize_url(u)
                            if not db.has_url(channel_id, n):
                                db.add(channel_id, n, None)
                if emb.url and IMG_URL_RE.fullmatch(emb.url):
                    n = normalize_url(emb.url)
                    if not db.has_url(channel_id, n):
                        db.add(channel_id, n, None)
            for u in IMG_URL_RE.findall(msg.content or ""):
                n = normalize_url(u)
                if not db.has_url(channel_id, n):
                    db.add(channel_id, n, None)
    except discord.Forbidden:
        log.warning("No permission to read history in channel %s", channel_id)
        return
    except Exception as e:
        log.warning("History scan failed for %s: %s", channel_id, e)

    sem = asyncio.Semaphore(6)

    async def hash_one(u: str):
        async with sem:
            try:
                data, _, _ = await safe_fetch(u)
                sha = sha256_bytes(data)
                if not db.has_sha(channel_id, sha):
                    db.add(channel_id, normalize_url(u), sha)
            except Exception:
                pass

    if to_hash:
        try:
            await asyncio.wait_for(asyncio.gather(*(hash_one(u) for u, _ in to_hash[:150])), timeout=90)
        except asyncio.TimeoutError:
            log.warning("Hashing existing attachments timed out in %s", channel_id)
    log.info("Scanned %d messages in channel %s (%d attachments hashed)", count, channel_id, len(to_hash))

# ---------------------------------------------------------------- search backends

async def ddgs_images(query: str, want: int) -> list[str]:
    def run():
        from ddgs import DDGS
        out = []
        for backend in ("duckduckgo", "bing", "auto"):
            try:
                res = DDGS().images(query, max_results=want, backend=backend)
                out = [r for r in res if r.get("image")]
                if out:
                    break
            except Exception as e:
                log.info("ddgs images backend %s failed: %s", backend, str(e)[:150])
        return out
    try:
        res = await asyncio.to_thread(run)
    except Exception as e:
        log.info("ddgs failed: %s", e)
        return []
    return [r["image"] for r in res]


async def ddgs_gifs(query: str, want: int) -> list[str]:
    """Query several image-search providers exposed by DDGS."""
    def run():
        from ddgs import DDGS

        results: list[str] = []
        seen: set[str] = set()
        backends = ("google", "yandex", "yahoo", "brave", "duckduckgo", "bing")
        for backend in backends:
            try:
                found = DDGS().images(f"{query} gif", max_results=want, backend=backend)
                for item in found:
                    url = item.get("image")
                    if url and url not in seen:
                        seen.add(url)
                        results.append(url)
            except Exception as e:
                log.info("ddgs GIF backend %s failed: %s", backend, str(e)[:150])
        return results

    try:
        return await asyncio.to_thread(run)
    except Exception as e:
        log.info("ddgs GIF search failed: %s", e)
        return []


async def commons_search(query: str, want: int, gifs_only: bool = False) -> list[str]:
    s = await session()
    q = f"{query} filemime:image/gif" if gifs_only else f"{query} filetype:bitmap|drawing"
    urls: list[str] = []
    offset = 0
    while len(urls) < want and offset < 500:
        params = {
            "action": "query", "generator": "search", "gsrsearch": q, "gsrnamespace": "6",
            "gsrlimit": "50", "gsroffset": str(offset), "prop": "imageinfo", "iiprop": "url|size|mime",
            "format": "json",
        }
        try:
            async with s.get("https://commons.wikimedia.org/w/api.php", params=params,
                             headers={"User-Agent": "OverseerMediaBot/1.0 (Discord media bot)"}) as r:
                data = await r.json(content_type=None)
        except Exception as e:
            log.info("commons failed: %s", e)
            break
        pages = (data.get("query") or {}).get("pages") or {}
        if not pages:
            break
        for p in sorted(pages.values(), key=lambda x: x.get("index", 0)):
            ii = (p.get("imageinfo") or [{}])[0]
            mime = ii.get("mime", "")
            u = (ii.get("url") or "").split("?")[0]
            if not u or not mime.startswith("image/") or mime == "image/svg+xml":
                continue
            if gifs_only and mime != "image/gif":
                continue
            urls.append(u)
        if "continue" not in data:
            break
        offset = data["continue"].get("gsroffset", offset + 50)
    return urls


async def bing_images(query: str, want: int, gifs_only: bool = False) -> list[str]:
    """Bing image search."""
    s = await session()
    urls: list[str] = []
    first = 1
    seen = set()
    while len(urls) < want and first < 1000:
        params = {"q": query, "async": "1", "first": str(first), "count": "35"}
        if gifs_only:
            params["qft"] = "+filterui:photo-animatedgif"
        try:
            async with s.get("https://www.bing.com/images/async", params=params) as r:
                text = await r.text()
        except Exception as e:
            log.info("bing failed: %s", e)
            break
        found = 0
        for m in re.findall(r'class="iusc"[^>]*m="([^"]+)"', text):
            try:
                meta = json.loads(html_lib.unescape(m))
            except Exception:
                continue
            u = meta.get("murl")
            found += 1
            if not u or u in seen:
                continue
            seen.add(u)
            if gifs_only and ".gif" not in u.lower():
                continue
            urls.append(u)
        if found == 0:
            break
        first += 35
    return urls


async def tenor_gifs(query: str, want: int) -> list[str]:
    s = await session()
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-") or "gif"
    try:
        async with s.get(f"https://tenor.com/search/{quote_plus(slug)}-gifs") as r:
            if r.status != 200:
                return []
            text = await r.text()
    except Exception as e:
        log.info("tenor failed: %s", e)
        return []
    urls = []
    for u in re.findall(r'https://media[0-9]?\.tenor\.com/[^"\\\s]+\.gif', text):
        if u not in urls:
            urls.append(u)
    return urls[:want]


async def image_candidates(query: str, want: int) -> AsyncIterator[str]:
    seen = set()
    for source in (lambda: ddgs_images(query, want), lambda: bing_images(query, want), lambda: commons_search(query, want)):
        for u in await source():
            if u not in seen:
                seen.add(u)
                yield u


async def gif_candidates(query: str, want: int) -> AsyncIterator[str]:
    seen = set()
    q = query if "gif" in query.lower() else f"{query} gif"
    sources = (
        ddgs_gifs(query, want),
        bing_images(q, want, gifs_only=True),
        tenor_gifs(query, want),
        commons_search(query, want, gifs_only=True),
    )
    # Run every source rather than treating later providers as fallbacks.
    results = await asyncio.gather(*sources, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            log.info("GIF source failed: %s", result)
            continue
        for u in result:
            if u not in seen:
                seen.add(u)
                yield u

# ---------------------------------------------------------------- /grab helpers

YOUTUBE_RE = re.compile(r"(?:youtube\.com/(?:watch\?|shorts/|embed/|live/)|youtu\.be/)", re.I)


def youtube_id(url: str) -> Optional[str]:
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    if host.endswith("youtu.be"):
        vid = p.path.strip("/").split("/")[0]
    elif "youtube" in host:
        qs = dict(parse_qsl(p.query))
        vid = qs.get("v")
        if not vid:
            m = re.match(r"/(?:shorts|embed|live)/([^/?]+)", p.path)
            vid = m.group(1) if m else None
    else:
        return None
    return vid if vid and re.fullmatch(r"[\w-]{6,20}", vid) else None


def parse_timestamp(ts: str) -> Optional[float]:
    ts = ts.strip().lower()
    if re.fullmatch(r"\d+(\.\d+)?", ts):
        return float(ts)
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", ts)
    if m and any(m.groups()) and ":" not in ts:
        h, mi, s = m.groups()
        return int(h or 0) * 3600 + int(mi or 0) * 60 + float(s or 0)
    parts = ts.split(":")
    if 2 <= len(parts) <= 3 and all(re.fullmatch(r"\d+(\.\d+)?", x) for x in parts):
        secs = 0.0
        for x in parts:
            secs = secs * 60 + float(x)
        return secs
    return None


async def run_cmd(*args: str, timeout: float = 120) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, b"", b"timeout"
    return proc.returncode, out, err


async def youtube_frame(url: str, seconds: float) -> tuple[Optional[bytes], str]:
    ytdlp = str(BASE_DIR / ".venv" / "bin" / "yt-dlp")
    if not os.path.exists(ytdlp):
        ytdlp = shutil.which("yt-dlp") or ""
    ffmpeg = shutil.which("ffmpeg")
    if not ytdlp or not ffmpeg:
        return None, "yt-dlp or ffmpeg is not available"
    tmp = tempfile.mkdtemp(prefix="ytframe-", dir="/tmp")
    try:
        start = max(0.0, seconds)
        end = start + 2
        fmt_ts = lambda s: f"{int(s // 3600):02d}:{int(s % 3600 // 60):02d}:{s % 60:06.3f}"
        rc, out, err = await run_cmd(
            ytdlp, "--js-runtimes", "node", "--no-playlist", "--quiet", "--no-warnings",
            "-f", "bestvideo[height<=1080][ext=mp4]/best[height<=1080]/best",
            "--download-sections", f"*{fmt_ts(start)}-{fmt_ts(end)}",
            "-o", os.path.join(tmp, "clip.%(ext)s"), url, timeout=150,
        )
        clips = [os.path.join(tmp, f) for f in os.listdir(tmp)]
        if not clips:
            return None, "yt-dlp could not download that section (timestamp past the end, or video unavailable)"
        frame = os.path.join(tmp, "frame.png")
        rc, out, err = await run_cmd(ffmpeg, "-y", "-loglevel", "error", "-i", clips[0], "-frames:v", "1", frame, timeout=60)
        if rc != 0 or not os.path.exists(frame):
            return None, "ffmpeg could not extract the frame"
        return Path(frame).read_bytes(), ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def srcset_best(srcset: str) -> Optional[str]:
    best, best_w = None, -1.0
    for part in srcset.split(","):
        bits = part.strip().split()
        if not bits:
            continue
        w = 0.0
        if len(bits) > 1:
            m = re.match(r"([\d.]+)(w|x)", bits[1])
            if m:
                w = float(m.group(1))
        if w >= best_w:
            best, best_w = bits[0], w
    return best


async def page_image_candidates(url: str) -> list[str]:
    data, ctype, final = await safe_fetch(url, max_bytes=15 * 1024 * 1024)
    if ctype.startswith("image/") or inspect_image(data):
        return [final]
    soup = BeautifulSoup(data, "html.parser")
    urls: list[str] = []

    def add(u: Optional[str]):
        if not u:
            return
        u = html_lib.unescape(u.strip())
        if u.startswith("data:"):
            return
        full = urljoin(final, u)
        if full not in urls and not re.search(r"\.svg(\?|$)", full, re.I):
            urls.append(full)

    for prop in ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"):
        for tag in soup.find_all("meta", attrs={"property": prop}) + soup.find_all("meta", attrs={"name": prop}):
            add(tag.get("content"))
    for link in soup.find_all("link", rel=lambda v: v and "image_src" in v):
        add(link.get("href"))
    for img in soup.find_all(["img", "source"]):
        for attr in ("srcset", "data-srcset"):
            if img.get(attr):
                add(srcset_best(img[attr]))
        for attr in ("src", "data-src", "data-original", "data-lazy-src"):
            add(img.get(attr))
        # skip declared tiny images
        try:
            w = int(re.sub(r"\D", "", img.get("width") or "") or 0)
            h = int(re.sub(r"\D", "", img.get("height") or "") or 0)
            if (0 < w < 120) or (0 < h < 120):
                for attr in ("src", "data-src"):
                    if img.get(attr):
                        full = urljoin(final, img[attr])
                        if full in urls and not any(full == x for x in urls[:0]):
                            urls.remove(full)
        except Exception:
            pass
    return urls

# ---------------------------------------------------------------- screenshot

async def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class GuardProxy:
    """Local HTTP/CONNECT proxy that blocks private/internal destinations, forwarding via the box egress proxy."""

    def __init__(self):
        self.server = None
        self.port = 0

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    @staticmethod
    async def _pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter):
        try:
            while True:
                data = await r.read(65536)
                if not data:
                    break
                w.write(data)
                await w.drain()
        except Exception:
            pass
        finally:
            try:
                w.close()
            except Exception:
                pass

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=30)
        except Exception:
            writer.close()
            return
        try:
            lines = head.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ", 2)
            if method.upper() == "CONNECT":
                hostport = target
                check_url = "https://" + hostport
                host = hostport.rsplit(":", 1)[0].strip("[]")
            else:
                p = urlsplit(target)
                check_url = target
                host = p.hostname or ""
            try:
                await assert_safe_url(check_url if method.upper() != "CONNECT" else f"https://{host}/")
            except UnsafeURL:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                writer.close()
                return
            up = urlsplit(EGRESS_PROXY)
            ur, uw = await asyncio.open_connection(up.hostname, up.port or 80)
            uw.write(head)
            await uw.drain()
            await asyncio.gather(self._pipe(reader, uw), self._pipe(ur, writer))
        except Exception:
            try:
                writer.close()
            except Exception:
                pass


async def _cdp_call(ws, counter: list, method: str, params: Optional[dict] = None, session_id: Optional[str] = None,
                    timeout: float = 60) -> dict:
    counter[0] += 1
    mid = counter[0]
    msg = {"id": mid, "method": method, "params": params or {}}
    if session_id:
        msg["sessionId"] = session_id
    await ws.send_json(msg)
    deadline = time.time() + timeout
    while time.time() < deadline:
        raw = await asyncio.wait_for(ws.receive(), timeout=max(1, deadline - time.time()))
        if raw.type != aiohttp.WSMsgType.TEXT:
            continue
        data = json.loads(raw.data)
        if data.get("id") == mid:
            if "error" in data:
                raise RuntimeError(f"CDP {method}: {data['error']}")
            return data.get("result", {})
        if data.get("method") == "Page.loadEventFired" and session_id and data.get("sessionId") == session_id:
            counter.append("loaded")
    raise TimeoutError(f"CDP {method} timed out")


async def screenshot_page(url: str, full_page: bool) -> bytes:
    await assert_safe_url(url)
    guard = GuardProxy()
    await guard.start()
    port = await _free_port()
    CHROME_PROFILE.mkdir(exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        CHROME_BIN, "--headless=new", "--disable-gpu", "--no-sandbox", "--disable-extensions",
        "--disable-dev-shm-usage", "--no-first-run", "--no-default-browser-check", "--hide-scrollbars",
        f"--user-data-dir={CHROME_PROFILE}", f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1",
        f"--proxy-server=http://127.0.0.1:{guard.port}", "--disable-quic", "--window-size=1280,800", "about:blank",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        s = await session()
        ws_url = None
        for _ in range(60):
            try:
                async with s.get(f"http://127.0.0.1:{port}/json/version") as r:
                    ws_url = (await r.json(content_type=None))["webSocketDebuggerUrl"]
                    break
            except Exception:
                await asyncio.sleep(0.25)
        if not ws_url:
            raise RuntimeError("Headless Chrome did not start.")
        async with s.ws_connect(ws_url, max_msg_size=64 * 1024 * 1024) as ws:
            c = [0]
            target = await _cdp_call(ws, c, "Target.createTarget", {"url": "about:blank"})
            att = await _cdp_call(ws, c, "Target.attachToTarget", {"targetId": target["targetId"], "flatten": True})
            sid = att["sessionId"]
            await _cdp_call(ws, c, "Page.enable", session_id=sid)
            await _cdp_call(ws, c, "Emulation.setDeviceMetricsOverride",
                            {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False}, session_id=sid)
            await _cdp_call(ws, c, "Page.navigate", {"url": url}, session_id=sid)
            # wait for load (max 25s), then let lazy content settle
            end = time.time() + 25
            while time.time() < end and "loaded" not in c:
                try:
                    raw = await asyncio.wait_for(ws.receive(), timeout=max(0.5, end - time.time()))
                    if raw.type == aiohttp.WSMsgType.TEXT:
                        d = json.loads(raw.data)
                        if d.get("method") == "Page.loadEventFired":
                            break
                except asyncio.TimeoutError:
                    break
            await asyncio.sleep(1.5)
            params = {"format": "png"}
            if full_page:
                metrics = await _cdp_call(ws, c, "Page.getLayoutMetrics", session_id=sid)
                size = metrics.get("cssContentSize") or metrics.get("contentSize")
                height = min(int(size["height"]), 16000)
                width = max(1280, min(int(size["width"]), 2560))
                params.update({"captureBeyondViewport": True,
                               "clip": {"x": 0, "y": 0, "width": width, "height": height, "scale": 1}})
            shot = await _cdp_call(ws, c, "Page.captureScreenshot", params, session_id=sid, timeout=90)
            import base64
            return base64.b64decode(shot["data"])
    finally:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        await guard.stop()

# ---------------------------------------------------------------- bot

class MediaBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(intents=intents, application_id=APP_ID)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        synced = await self.tree.sync(guild=GUILD)
        log.info("Synced %d slash commands to guild %s: %s", len(synced), GUILD_ID,
                 ", ".join("/" + c.name for c in synced))

    async def on_ready(self):
        log.info("Logged in as %s (id %s)", self.user, self.user.id if self.user else "?")


bot = MediaBot()


async def guard(interaction: discord.Interaction) -> bool:
    if ALLOWED_USER_ID and interaction.user.id == ALLOWED_USER_ID:
        return True
    log.info("Denied command /%s from user %s", interaction.command.name if interaction.command else "?", interaction.user.id)
    await interaction.response.send_message(DENIED, ephemeral=True)
    return False


async def prepare(interaction: discord.Interaction) -> Poster:
    await interaction.response.defer(thinking=True)
    async with lock_for(interaction.channel_id):
        await scan_channel_history(interaction.channel, interaction.channel_id)
    return None  # placeholder, replaced below


@bot.tree.command(name="grab", description="Grab image(s) from a webpage, direct image, or YouTube URL.", guild=GUILD)
@app_commands.default_permissions(administrator=True)
@app_commands.describe(url="Public webpage, direct image, or YouTube URL",
                       count="How many unique images to pull (default 1, no maximum)",
                       timestamp="For YouTube: frame time, e.g. 1:23 or 00:01:23")
async def grab(interaction: discord.Interaction, url: str, count: app_commands.Range[int, 1, None] = 1,
               timestamp: Optional[str] = None):
    if not await guard(interaction):
        return
    try:
        await assert_safe_url(url)
    except UnsafeURL as e:
        await interaction.response.send_message(f"Can't use that URL: {e}", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    async with lock_for(interaction.channel_id):
        await scan_channel_history(interaction.channel, interaction.channel_id)
        poster = Poster(interaction, int(count), "image")
        try:
            if YOUTUBE_RE.search(url) and youtube_id(url):
                vid = youtube_id(url)
                if timestamp:
                    secs = parse_timestamp(timestamp)
                    if secs is None:
                        poster.notes.append(f"Couldn't parse timestamp '{timestamp}'.")
                    else:
                        frame, why = await youtube_frame(url, secs)
                        if frame:
                            await poster.consider_bytes(frame, f"youtube:{vid}@{secs:g}", filename_prefix="youtube_frame")
                        else:
                            poster.notes.append(f"Frame grab failed ({why}); used thumbnails instead.")
                if not poster.done:
                    for name in ("maxresdefault", "sddefault", "hqdefault", "mqdefault", "0", "1", "2", "3"):
                        if poster.done:
                            break
                        await poster.consider_url(f"https://i.ytimg.com/vi/{vid}/{name}.jpg")
            else:
                cands = await page_image_candidates(url)
                direct = len(cands) == 1
                for c in cands:
                    if poster.done:
                        break
                    await poster.consider_url(c, filter_small=not direct, referer=url)
            await poster.flush()
            if poster.messages_sent == 0:
                await interaction.followup.send(poster.summary() if (poster.duplicates or poster.notes) else
                                                "No usable images found at that URL. " + " ".join(poster.notes))
            else:
                await poster.channel.send(poster.summary())
        except UnsafeURL as e:
            await interaction.followup.send(f"Can't use that URL: {e}")
        except Exception as e:
            log.exception("grab failed")
            await interaction.followup.send(f"Grab failed: {type(e).__name__}: {str(e)[:200]}")


@bot.tree.command(name="screenshot", description="Screenshot a public webpage.", guild=GUILD)
@app_commands.default_permissions(administrator=True)
@app_commands.describe(url="Public webpage URL", full_page="Capture the full scrollable page (default: 1280x800 viewport)")
async def screenshot(interaction: discord.Interaction, url: str, full_page: bool = False):
    if not await guard(interaction):
        return
    try:
        await assert_safe_url(url)
    except UnsafeURL as e:
        await interaction.response.send_message(f"Can't use that URL: {e}", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    async with lock_for(interaction.channel_id):
        await scan_channel_history(interaction.channel, interaction.channel_id)
        poster = Poster(interaction, 1, "screenshot")
        try:
            png = await screenshot_page(url, full_page)
            if len(png) > MAX_BYTES:
                with Image.open(io.BytesIO(png)) as im:
                    im = im.convert("RGB")
                    buf = io.BytesIO()
                    im.save(buf, "JPEG", quality=85)
                    png = buf.getvalue()
            norm = "screenshot:" + normalize_url(url) + ("#full" if full_page else "#viewport")
            await poster.consider_bytes(png, norm, filename_prefix="screenshot")
            await poster.flush()
            if poster.messages_sent == 0:
                if poster.duplicates:
                    await interaction.followup.send("Skipped 1 duplicate: this screenshot is already posted in this channel.")
                else:
                    await interaction.followup.send("Screenshot could not be posted (too large or invalid).")
            elif poster.duplicates:
                await poster.channel.send(poster.summary())
        except Exception as e:
            log.exception("screenshot failed")
            await interaction.followup.send(f"Screenshot failed: {type(e).__name__}: {str(e)[:200]}")


@bot.tree.command(name="search", description="Search and post images or GIFs.", guild=GUILD)
@app_commands.default_permissions(administrator=True)
@app_commands.describe(query="What to search for", kind="Images or GIFs (default Images)",
                       count="How many unique results to post (default 1, no maximum)")
@app_commands.rename(kind="type")
@app_commands.choices(kind=[app_commands.Choice(name="Images", value="images"),
                            app_commands.Choice(name="GIFs", value="gifs")])
async def search(interaction: discord.Interaction, query: str,
                 kind: Optional[app_commands.Choice[str]] = None,
                 count: app_commands.Range[int, 1, None] = 1):
    if not await guard(interaction):
        return
    await interaction.response.defer(thinking=True)
    gifs = bool(kind and kind.value == "gifs")
    async with lock_for(interaction.channel_id):
        await scan_channel_history(interaction.channel, interaction.channel_id)
        poster = Poster(interaction, int(count), "GIF" if gifs else "image")
        try:
            want = max(40, int(count) * 3)
            gen = gif_candidates(query, want) if gifs else image_candidates(query, want)
            async for u in gen:
                if poster.done:
                    break
                await poster.consider_url(u, require_gif=gifs)
            await poster.flush()
            if poster.messages_sent == 0:
                await interaction.followup.send("No new results posted. " + poster.summary())
            else:
                await poster.channel.send(poster.summary())
        except Exception as e:
            log.exception("search failed")
            await interaction.followup.send(f"Search failed: {type(e).__name__}: {str(e)[:200]}")


if __name__ == "__main__":
    if not TOKEN or not ALLOWED_USER_ID or not GUILD_ID:
        raise SystemExit("Missing DISCORD_BOT_TOKEN, ALLOWED_USER_ID or DISCORD_GUILD_ID")
    bot.run(TOKEN, log_handler=None)
