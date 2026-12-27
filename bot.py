#!/usr/bin/env python3
"""Overseer Media Bot: /grab, /screenshot, /search for Global Hangout.

Restricted to ALLOWED_USER_ID (overseer_indy). Per-channel dedupe in posted.db.
"""
from __future__ import annotations

import asyncio
import hashlib
import html as html_lib
import http.cookiejar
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
from urllib.parse import parse_qsl, quote_plus, unquote, urlencode, urljoin, urlsplit, urlunsplit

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
BATCH_MAX_BYTES = 20 * 1024 * 1024  # stay under Discord's per-request upload limit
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
        if host.endswith(".wixmp.com"):
            # DeviantArt signs image URLs with a rotating token.
            kept = [(k, v) for k, v in kept if k.lower() != "token"]
        query = urlencode(kept)
    if scheme in ("http", "https"):
        scheme = "https"
    return urlunsplit((scheme, host, path, query, ""))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def media_size_allowed(value) -> bool:
    """Accept unknown sizes; reject only metadata that exceeds Discord's limit."""
    try:
        return value is None or int(value) <= MAX_BYTES
    except (TypeError, ValueError):
        return True


VIDEO_EXTENSIONS = {"mp4", "webm", "mov", "m4v", "avi", "mkv", "wmv"}
BOORU_SEARCH_POOL = 250


def video_format(data: bytes, content_type: str = "") -> Optional[str]:
    """Identify common video containers before attaching downloaded bytes."""
    ctype = (content_type or "").split(";", 1)[0].lower()
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm" if "webm" in ctype else "mkv"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return "avi"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12].lower()
        return "mov" if brand in {b"qt  ", b"mjp2"} else "mp4"
    return None


def is_youtube_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def is_rule34video_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return host == "rule34video.com" or host.endswith(".rule34video.com")


def is_pmvhaven_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return host == "pmvhaven.com" or host.endswith(".pmvhaven.com")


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
    for _ in range(max_redirects + 1):
        await assert_safe_url(current)
        headers = {"Referer": referer} if referer else {}
        if (urlsplit(current).hostname or "").lower().endswith(".wikimedia.org"):
            # Wikimedia rate-limits browser User-Agents sent by non-browser clients.
            headers["User-Agent"] = COMMONS_UA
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

    async def consider_video_url(self, url: str) -> bool:
        if self.done:
            return False
        norm = normalize_url(url)
        if norm in self.seen_url or db.has_url(self.channel_id, norm):
            self.duplicates += 1
            return False
        self.seen_url.add(norm)
        try:
            if is_youtube_url(url) or is_rule34video_url(url) or is_pmvhaven_url(url):
                data = await download_external_video(url)
                content_type = "video/mp4"
                final_norm = norm
            else:
                data, content_type, final = await safe_fetch(url)
                final_norm = normalize_url(final)
        except Exception as e:
            log.info("video download failed %s: %s", url[:120], e)
            self.skipped_bad += 1
            return False
        if final_norm != norm and db.has_url(self.channel_id, final_norm):
            self.duplicates += 1
            return False
        if len(data) > MAX_BYTES:
            self.skipped_bad += 1
            return False
        detected_extension = video_format(data, content_type)
        if detected_extension is None:
            self.skipped_bad += 1
            return False
        sha = sha256_bytes(data)
        if sha in self.seen_sha or db.has_sha(self.channel_id, sha):
            self.duplicates += 1
            return False
        self.seen_sha.add(sha)
        idx = self.posted + len(self.batch) + 1
        extension = detected_extension
        if final_norm != norm:
            self.seen_url.add(final_norm)
            self._extra = getattr(self, "_extra", {})
            self._extra[sha] = final_norm
        await self.add_to_batch(Media(data, f"video_{idx}.{extension}", norm, sha))
        return True

    async def add_to_batch(self, media: Media) -> None:
        if self.batch and sum(len(m.data) for m in self.batch) + len(media.data) > BATCH_MAX_BYTES:
            await self.flush()
        self.batch.append(media)
        if len(self.batch) >= BATCH:
            await self.flush()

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
        if extra_norm and extra_norm != norm:
            self.seen_url.add(extra_norm)
            self._extra = getattr(self, "_extra", {})
            self._extra[sha] = extra_norm
        await self.add_to_batch(Media(data, f"{filename_prefix}_{idx}.{info['ext']}", norm, sha))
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
        if self.skipped_bad:
            parts.append(f"Skipped {self.skipped_bad} invalid, oversized, or unavailable result{'s' if self.skipped_bad != 1 else ''}.")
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

NSFW_TERMS = re.compile(
    r"\b(porn\w*|xxx|nsfw|sex|sexy|nude\w*|naked|hentai|erotic\w*|milf|boobs?|tits|pussy|dick|cock|"
    r"blowjob|anal|fetish|lingerie|bikini\s*babe|onlyfans|escort|cum|orgasm|bdsm|topless|playboy|"
    r"loli|lolicon|shota|shotacon|rule\s*34|r34|ecchi|lewd|ahegao|booru)\b",
    re.I,
)
BLOCKED_MEDIA_HOSTS = ("rule34.xxx", "rule34video.com", "gelbooru.com", "donmai.us", "e621.net", "yande.re",
                       "konachan.com", "konachan.net", "safebooru.org", "xbooru.com", "realbooru.com",
                       "tbib.org", "hypnohub.net", "pmvhaven.com")


def looks_nsfw(*texts: Optional[str]) -> bool:
    for t in texts:
        if not t or not isinstance(t, str):
            continue
        text = unquote(t)
        if NSFW_TERMS.search(text) or NSFW_TERMS.search(re.sub(r"[_\-./+]", " ", text)):
            return True
        if text.startswith(("http://", "https://")):
            host = (urlsplit(text).hostname or "").lower()
            if any(host == h or host.endswith("." + h) for h in BLOCKED_MEDIA_HOSTS):
                return True
    return False


def url_extension(url: str) -> str:
    name = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def likely_gifs(urls: list[str]) -> list[str]:
    """Drop URLs that name another image format and put .gif URLs first."""
    kept = [u for u in urls if url_extension(u) not in {"jpg", "jpeg", "png", "webp", "bmp", "svg", "avif"}]
    return sorted(kept, key=lambda u: ".gif" not in u.lower())


BING_SAFE_COOKIE = "ADLT=STRICT; SRCHHPGUSR=ADLT=STRICT"


def ddgs_client():
    from ddgs import DDGS
    from ddgs.engines.bing_images import BingImages
    from ddgs.engines.duckduckgo_images import DuckduckgoImages

    # primp rejects the hop-by-hop Connection header this engine sends.
    DuckduckgoImages.headers_update = {
        k: v for k, v in DuckduckgoImages.headers_update.items() if k.lower() != "connection"
    }
    # The ddgs Bing engine ignores safesearch, so add strict SafeSearch to its requests.
    if not getattr(BingImages, "_strict_safesearch", False):
        original = BingImages.build_payload

        def build_payload(self, *args, **kwargs):
            payload = original(self, *args, **kwargs)
            payload["adlt"] = "strict"
            return payload

        BingImages.build_payload = build_payload
        BingImages.headers_update = {**BingImages.headers_update, "Cookie": BING_SAFE_COOKIE}
        BingImages._strict_safesearch = True
    return DDGS()


def ddgs_safe_urls(results) -> list[str]:
    return [r["image"] for r in results
            if r.get("image") and not looks_nsfw(r.get("title"), r.get("image"), r.get("url"))]


async def ddgs_images(query: str, want: int) -> list[str]:
    def run():
        out = []
        for backend in ("duckduckgo", "bing", "auto"):
            try:
                res = ddgs_client().images(query, safesearch="on", max_results=want, backend=backend)
                out = ddgs_safe_urls(res)
                if out:
                    break
            except Exception as e:
                log.info("ddgs images backend %s failed: %s", backend, str(e)[:150])
        return out
    try:
        res = await asyncio.to_thread(run)
    except Exception as e:
        raise RuntimeError(f"DDGS image search failed: {str(e)[:120]}") from e
    if not res:
        raise RuntimeError("DDGS image search returned no results")
    return res


async def ddgs_gifs(query: str, want: int) -> list[str]:
    """Query the image-search providers exposed by DDGS."""
    def run():
        results: list[str] = []
        seen: set[str] = set()
        # ddgs only ships these two image engines; unknown names silently fall back to them.
        for backend in ("duckduckgo", "bing"):
            try:
                found = ddgs_client().images(f"{query} gif", safesearch="on", max_results=want, backend=backend)
                for url in ddgs_safe_urls(found):
                    if url not in seen:
                        seen.add(url)
                        results.append(url)
            except Exception as e:
                log.info("ddgs GIF backend %s failed: %s", backend, str(e)[:150])
        return results

    try:
        results = await asyncio.to_thread(run)
    except Exception as e:
        raise RuntimeError(f"DDGS GIF search failed: {str(e)[:120]}") from e
    results = likely_gifs(results)
    if not results:
        raise RuntimeError("DDGS GIF search returned no results")
    return results


COMMONS_UA = "OverseerMediaBot/1.0 (https://github.com/HyperEscanorSimp/discordImageBot)"
COMMONS_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp"}


async def commons_api(params: dict) -> dict:
    s = await session()
    for attempt in range(2):
        async with s.get("https://commons.wikimedia.org/w/api.php", params=params,
                         headers={"User-Agent": COMMONS_UA}) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}")
            data = await r.json(content_type=None)
        error = data.get("error")
        if not error:
            return data
        code = error.get("code", "unknown error")
        if attempt == 1 or "busy" not in code:
            raise RuntimeError(code)
        await asyncio.sleep(1)
    raise RuntimeError("unknown error")


async def commons_rest_pages(q: str, want: int, info_params: dict) -> list[dict]:
    """Fallback search through the Wikimedia REST API when the action API search is busy."""
    s = await session()
    async with s.get("https://commons.wikimedia.org/w/rest.php/v1/search/page",
                     params={"q": q, "limit": str(min(max(want, 20), 100))},
                     headers={"User-Agent": COMMONS_UA}) as r:
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status}")
        data = await r.json(content_type=None)
    ids = [str(p["id"]) for p in data.get("pages") or [] if str(p.get("key", "")).startswith("File:")]
    pages = []
    for i in range(0, len(ids), 50):
        chunk = ids[i:i + 50]
        found = ((await commons_api({**info_params, "pageids": "|".join(chunk)})).get("query") or {}).get("pages") or {}
        pages.extend(found[pid] for pid in chunk if pid in found)
    return pages


def commons_url(page: dict, gifs_only: bool) -> Optional[str]:
    ii = (page.get("imageinfo") or [{}])[0]
    mime = ii.get("mime", "")
    u = (ii.get("url") or "").split("?")[0]
    if not u or mime not in COMMONS_MIMES:
        return None
    if gifs_only and mime != "image/gif":
        return None
    if looks_nsfw(page.get("title"), u):
        return None
    if not media_size_allowed(ii.get("size")):
        thumb = (ii.get("thumburl") or "").split("?")[0]
        if gifs_only or not thumb or thumb == u:
            return None
        return thumb
    return u


async def commons_search(query: str, want: int, gifs_only: bool = False) -> list[str]:
    q = f"{query} filemime:image/gif" if gifs_only else f"{query} filetype:bitmap|drawing"
    info_params = {"action": "query", "prop": "imageinfo", "iiprop": "url|size|mime", "format": "json"}
    if not gifs_only:
        info_params["iiurlwidth"] = "1920"
    urls: list[str] = []
    offset = 0
    while len(urls) < want and offset < 500:
        params = {
            **info_params, "generator": "search", "gsrsearch": q, "gsrnamespace": "6",
            "gsrlimit": "50", "gsroffset": str(offset),
        }
        try:
            data = await commons_api(params)
        except Exception as e:
            if urls:
                break
            try:
                pages = await commons_rest_pages(q, want, info_params)
            except Exception:
                raise RuntimeError(f"Wikimedia Commons: {str(e)[:120]}") from e
            urls.extend(u for u in (commons_url(p, gifs_only) for p in pages) if u)
            break
        pages = (data.get("query") or {}).get("pages") or {}
        if not pages:
            break
        for p in sorted(pages.values(), key=lambda x: x.get("index", 0)):
            u = commons_url(p, gifs_only)
            if u:
                urls.append(u)
        if "continue" not in data:
            break
        offset = data["continue"].get("gsroffset", offset + 50)
    if not urls:
        raise RuntimeError("Wikimedia Commons returned no results")
    return urls


async def bing_images(query: str, want: int, gifs_only: bool = False) -> list[str]:
    """Bing image search with strict SafeSearch (adlt=strict + ADLT=STRICT cookie)."""
    s = await session()
    urls: list[str] = []
    first = 1
    seen = set()
    while len(urls) < want and first < 1000:
        params = {"q": query, "async": "1", "first": str(first), "count": "35", "adlt": "strict"}
        if gifs_only:
            params["qft"] = "+filterui:photo-animatedgif"
        try:
            async with s.get("https://www.bing.com/images/async", params=params,
                             headers={"Cookie": BING_SAFE_COOKIE}) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                text = await r.text()
        except Exception as e:
            if urls:
                break
            raise RuntimeError(f"Bing image search: {str(e)[:120]}") from e
        new = 0
        for m in re.findall(r'class="iusc"[^>]*m="([^"]+)"', text):
            try:
                meta = json.loads(html_lib.unescape(m))
            except Exception:
                continue
            u = meta.get("murl")
            if not u or u in seen:
                continue
            seen.add(u)
            new += 1
            if looks_nsfw(meta.get("t"), u, meta.get("purl")):
                continue
            urls.append(u)
        if new == 0:
            # Bing often serves the first page again for later offsets.
            break
        first += 35
    if gifs_only:
        urls = likely_gifs(urls)
    if not urls:
        raise RuntimeError("Bing image search returned no results")
    return urls


def tenor_results(text: str) -> list[str]:
    """Read one GIF per result from Tenor's embedded search data."""
    m = re.search(r'<script id="store-cache"[^>]*>(.*?)</script>', text, re.S)
    if not m:
        return []
    try:
        store = json.loads(m.group(1))
    except ValueError:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    stack = [store]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
            continue
        if not isinstance(node, dict):
            continue
        formats = node.get("media_formats")
        if not isinstance(formats, dict):
            stack.extend(reversed(list(node.values())))
            continue
        key = str(node.get("id") or "")
        if key in seen:
            continue
        seen.add(key)
        tags = " ".join(t for t in node.get("tags") or [] if isinstance(t, str))
        if looks_nsfw(node.get("title"), node.get("h1_title"), node.get("long_title"),
                      node.get("content_description"), node.get("itemurl"), tags):
            continue
        for name in ("gif", "mediumgif", "tinygif"):
            fmt = formats.get(name) or {}
            url = fmt.get("url")
            if url and media_size_allowed(fmt.get("size")):
                if not looks_nsfw(url):
                    urls.append(url)
                break
    return urls


async def tenor_gifs(query: str, want: int) -> list[str]:
    s = await session()
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-") or "gif"
    try:
        async with s.get(f"https://tenor.com/search/{quote_plus(slug)}-gifs") as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}")
            text = await r.text()
    except Exception as e:
        raise RuntimeError(f"Tenor: {str(e)[:120]}") from e
    urls = tenor_results(text)
    if not urls and 'id="store-cache"' not in text:
        seen = set()
        for u in re.findall(r'https://media[0-9]?\.tenor\.com/[^"\\\s]+\.gif', text):
            m = re.search(r"tenor\.com/(?:m/)?([\w-]{11})", u)
            key = m.group(1) if m else u
            if key not in seen and not looks_nsfw(u):
                seen.add(key)
                urls.append(u)
    if not urls:
        raise RuntimeError("Tenor returned no direct GIF URLs")
    return urls[:want]


def deviantart_media_urls(text: str, gifs_only: bool = False) -> list[str]:
    """Read one full-size, non-mature media URL per deviation from DeviantArt's embedded page state."""
    m = re.search(r'window\.__INITIAL_STATE__\s*=\s*JSON\.parse\((".*?")\);', text, re.S)
    if not m:
        return []
    try:
        state = json.loads(json.loads(m.group(1).replace("\\'", "'")))
    except ValueError:
        return []
    allowed = {"gif"} if gifs_only else {"jpg", "jpeg", "png", "gif", "webp", "bmp"}
    urls: list[str] = []
    seen: set[str] = set()
    stack = [state]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
            continue
        if not isinstance(node, dict):
            continue
        media = node.get("media")
        if not (isinstance(media, dict) and media.get("baseUri")):
            stack.extend(reversed(list(node.values())))
            continue
        base = media["baseUri"]
        if base in seen:
            continue
        seen.add(base)
        if node.get("isMature") or node.get("isNsfg") or node.get("isBlocked") or node.get("matureLevel"):
            continue
        if looks_nsfw(node.get("title"), node.get("url"), media.get("prettyName")):
            continue
        types = {t.get("t"): t for t in media.get("types") or [] if isinstance(t, dict)}
        variant = types.get("fullview") or types.get("preview")
        if not variant:
            continue
        path = (variant.get("c") or "").replace("<prettyName>", media.get("prettyName") or "")
        if "blur" in path:
            continue
        url = base + path
        if url_extension(url) not in allowed:
            continue
        if not path and not media_size_allowed(variant.get("f")):
            continue
        tokens = media.get("token") or []
        index = variant.get("r", 0) or 0
        if isinstance(index, int) and 0 <= index < len(tokens):
            url += "?token=" + tokens[index]
        urls.append(url)
    return urls


async def deviantart_search(query: str, want: int, gifs_only: bool = False) -> list[str]:
    """Extract image CDN URLs from DeviantArt's public search pages."""
    s = await session()
    label = "GIF" if gifs_only else "image"
    urls: list[str] = []
    seen: set[str] = set()
    for page in (1, 2, 3):
        try:
            async with s.get(
                "https://www.deviantart.com/search",
                params={"q": f"{query} gif" if gifs_only else query, "page": str(page)},
                headers={"User-Agent": "OverseerMediaBot/1.0"},
            ) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                text = await r.text()
        except Exception as e:
            if urls:
                break
            raise RuntimeError(f"DeviantArt {label} search: {str(e)[:120]}") from e
        fresh = [u for u in deviantart_media_urls(text, gifs_only) if normalize_url(u) not in seen]
        if not fresh:
            break
        for u in fresh:
            seen.add(normalize_url(u))
            urls.append(u)
        if len(urls) >= want:
            break
    if not urls:
        raise RuntimeError(f"DeviantArt returned no direct {label} URLs")
    return urls[:want]


async def deviantart_gifs(query: str, want: int) -> list[str]:
    return await deviantart_search(query, want, gifs_only=True)


async def deviantart_images(query: str, want: int) -> list[str]:
    return await deviantart_search(query, want)


async def rule34_gifs(query: str, want: int) -> list[str]:
    """Query Rule34's public post API for animated GIF file URLs."""
    return await booru_search("Rule34", "https://api.rule34.xxx/index.php", query, want, gifs_only=True)


async def rule34_images(query: str, want: int) -> list[str]:
    """Query Rule34's public post API for image file URLs."""
    return await booru_search("Rule34", "https://api.rule34.xxx/index.php", query, want)


async def rule34_videos(query: str, want: int) -> list[str]:
    """Query Rule34 for posts tagged as video and return direct file URLs."""
    return await booru_search("Rule34", "https://api.rule34.xxx/index.php", f"{query} video",
                              max(want * 10, 100))


async def booru_videos(name: str, endpoint: str, query: str, want: int) -> list[str]:
    return await booru_search(name, endpoint, f"{query} video", max(want * 10, BOORU_SEARCH_POOL))


async def youtube_videos(query: str, want: int) -> list[str]:
    """Search YouTube without an API key using yt-dlp's search extractor."""
    def run() -> list[str]:
        import yt_dlp
        options = {"quiet": True, "skip_download": True, "extract_flat": True, "noplaylist": True,
                   "playlistend": want, "age_limit": 0,
                   "http_headers": {"YouTube-Restrict": "Strict"}}  # YouTube restricted mode
        # sp=EgIYAQ== limits results to videos under four minutes, which are likelier to fit MAX_BYTES.
        searches = (f"https://www.youtube.com/results?search_query={quote_plus(query)}&sp=EgIYAQ%253D%253D",
                    f"ytsearch{want}:{query}")
        found: list[tuple[float, str]] = []
        last_error = None
        for target in searches:
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    ydl.cookiejar.set_cookie(http.cookiejar.Cookie(
                        0, "PREF", "f2=8000000", None, False, ".youtube.com", True, True, "/", True,
                        True, None, True, None, None, {}))
                    info = ydl.extract_info(target, download=False)
            except Exception as e:
                last_error = e
                continue
            for entry in info.get("entries") or []:
                if not entry:
                    continue
                url = entry.get("webpage_url") or entry.get("url")
                if not url and entry.get("id"):
                    url = f"https://www.youtube.com/watch?v={entry['id']}"
                if not url or not is_youtube_url(url) or not youtube_id(url):
                    continue
                duration = entry.get("duration") or 0
                if duration > 600 or entry.get("live_status") in ("is_live", "is_upcoming"):
                    continue
                if looks_nsfw(entry.get("title"), entry.get("description"), entry.get("channel")):
                    continue
                found.append((duration or 600, url))
            if found:
                break
        if not found and last_error:
            raise last_error
        found.sort(key=lambda item: item[0])
        return list(dict.fromkeys(url for _, url in found))

    try:
        return await asyncio.to_thread(run)
    except Exception as e:
        raise RuntimeError(f"YouTube: {str(e)[:120]}") from e


async def pmvhaven_videos(query: str, want: int) -> list[str]:
    """Find PMVHaven video pages and direct media URLs."""
    s = await session()
    pages = (
        f"https://pmvhaven.com/?s={quote_plus(query)}",
        f"https://pmvhaven.com/search/{quote_plus(query)}/",
    )
    urls: list[str] = []
    for page in pages:
        try:
            async with s.get(page, headers={"User-Agent": UA}) as r:
                if r.status != 200:
                    continue
                text = await r.text()
        except Exception:
            continue
        text = (html_lib.unescape(text)
                .replace(r"\u002F", "/")
                .replace(r"\/", "/"))
        candidates = re.findall(
            r"(?:(?:https?:)?//)[^\"'<>\s]+(?:\.(?:mp4|webm|mov|m4v|avi|mkv|wmv)(?:\?[^\"'<>\s]*)?|/[^\"'<>\s]*)",
            text, re.I)
        for raw_url in candidates:
            url = urljoin("https://pmvhaven.com/", raw_url)
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                continue
            if is_pmvhaven_url(url) and any(part in parsed.path.lower() for part in ("/search", "/tag/", "/category/")):
                continue
            if url not in urls:
                urls.append(url)
                if len(urls) >= want:
                    return urls
    if not urls:
        raise RuntimeError("PMVHaven returned no video candidates")
    return urls


async def rule34video_videos(query: str, want: int) -> list[str]:
    """Find Rule34Video pages and direct media URLs from its public search page."""
    s = await session()
    search_url = f"https://rule34video.com/search/{quote_plus(query)}/"
    try:
        async with s.get(search_url, headers={"User-Agent": UA}) as r:
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}")
            text = (html_lib.unescape(await r.text())
                    .replace(r"\u002F", "/")
                    .replace(r"\/", "/"))
    except Exception as e:
        raise RuntimeError(f"Rule34Video: {str(e)[:120]}") from e
    candidates = re.findall(
        r"https?://rule34video\.com/[^\"'<>\s]+|https?://[^\"'<>\s]+\.(?:mp4|webm|mov|m4v)(?:\?[^\"'<>\s]*)?",
        text,
        re.I,
    )
    urls: list[str] = []
    for url in candidates:
        url = url.rstrip(".,);]")
        if url not in urls:
            urls.append(url)
        if len(urls) >= want:
            break
    if not urls:
        raise RuntimeError("Rule34Video returned no video candidates")
    return urls


# Prefer the best stream under MAX_BYTES, using estimated sizes when the exact size is unknown.
VIDEO_FORMAT = "/".join((
    "b[filesize<8M]",
    "b[filesize_approx<8M]",
    "bv*[filesize<6M]+ba[filesize<2M]",
    "bv*[filesize_approx<6M]+ba[filesize_approx<2M]",
    "bv*[filesize<8M]",
    "bv*[filesize_approx<8M]",
    "w[filesize<?8M][filesize_approx<?8M]",
))


async def download_external_video(url: str) -> bytes:
    def run() -> bytes:
        import yt_dlp
        with tempfile.TemporaryDirectory() as directory:
            output = str(Path(directory) / "video.%(ext)s")
            options = {
                "quiet": True,
                "no_warnings": True,
                "noprogress": True,
                "noplaylist": True,
                "retries": 1,
                "fragment_retries": 1,
                "socket_timeout": 30,
                "format": VIDEO_FORMAT,
                "outtmpl": output,
                "max_filesize": MAX_BYTES,
                "merge_output_format": "mp4",
                "age_limit": 0,
                "js_runtimes": {"deno": {}, "node": {}},
            }
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.download([url])
            files = [f for f in Path(directory).glob("video.*") if f.suffix not in (".part", ".ytdl")]
            if not files:
                raise RuntimeError("Video downloader did not produce a video file")
            return max(files, key=lambda f: f.stat().st_size).read_bytes()

    return await asyncio.to_thread(run)


async def booru_search(name: str, endpoint: str, query: str, want: int,
                       gifs_only: bool = False) -> list[str]:
    tags = " ".join(query.split())
    if gifs_only and "animated_gif" not in tags.lower():
        tags += " animated_gif"
    limit = min(max(want, BOORU_SEARCH_POOL), 1000)
    variants = [tags]
    words = query.split()
    plain_tags = " ".join(words)
    if words and words[-1] in {"video", "animated_gif"} and len(words) > 1:
        underscored = "_".join(words[:-1]) + " " + words[-1]
    else:
        underscored = "_".join(words)
    if underscored and underscored != plain_tags:
        variants.append(underscored + (" animated_gif" if gifs_only else ""))
    all_posts = []
    failures = []
    user_agent = (
        "OverseerMediaBot/1.0 (https://github.com/HyperEscanorSimp/discordImageBot)"
        if "e621.net" in endpoint else "OverseerMediaBot/1.0"
    )
    for variant in dict.fromkeys(variants):
        params = {"limit": str(limit), "tags": variant}
        if any(host in endpoint for host in ("gelbooru", "rule34", "safebooru")):
            params.update({"page": "dapi", "s": "post", "q": "index", "json": "1"})
        try:
            async with (await session()).get(endpoint, params=params, headers={"User-Agent": user_agent}) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                data = await r.json(content_type=None)
            posts = data if isinstance(data, list) else data.get("posts", []) if isinstance(data, dict) else []
            all_posts.extend(posts)
        except Exception as e:
            failures.append(str(e)[:120])
    if not all_posts and failures:
        raise RuntimeError(f"{name}: {failures[0]}")

    urls = []
    for item in all_posts:
        if isinstance(item, dict):
            file_info = item.get("file") if isinstance(item.get("file"), dict) else {}
            url = (item.get("file_url") or item.get("large_file_url") or item.get("source")
                   or file_info.get("url"))
            size = item.get("file_size") or file_info.get("size")
            if url and url not in urls and media_size_allowed(size):
                urls.append(url)
    return urls


async def collect_search_sources(sources, errors: Optional[list[str]] = None) -> list[str]:
    results = await asyncio.gather(*(source for _, source in sources), return_exceptions=True)
    source_results: list[list[str]] = []
    for (name, _), result in zip(sources, results):
        if isinstance(result, Exception):
            if errors is not None:
                errors.append(f"{name} unavailable")
            log.info("%s failed: %s", name, result)
            source_results.append([])
        else:
            source_results.append(result)
    # Interleave providers so an early source cannot consume the entire post target.
    urls: list[str] = []
    for index in range(max((len(result) for result in source_results), default=0)):
        for result in source_results:
            if index < len(result):
                urls.append(result[index])
    return urls


# Booru and adult video sources are disabled in every search path below.
async def image_candidates(query: str, want: int, errors: Optional[list[str]] = None) -> AsyncIterator[str]:
    seen = set()
    sources = (
        ("image search", ddgs_images(query, want)),
        ("Bing", bing_images(query, want)),
        ("Wikimedia Commons", commons_search(query, want)),
        ("DeviantArt", deviantart_images(query, want)),
        # ("Rule34", rule34_images(query, want)),
        # ("Gelbooru", booru_search("Gelbooru", "https://gelbooru.com/index.php", query, want)),
        # ("Danbooru", booru_search("Danbooru", "https://danbooru.donmai.us/posts.json", query, want)),
        # ("e621", booru_search("e621", "https://e621.net/posts.json", query, want)),
        # ("Yande.re", booru_search("Yande.re", "https://yande.re/post.json", query, want)),
        # ("Konachan", booru_search("Konachan", "https://konachan.com/post.json", query, want)),
        # ("Safebooru", booru_search("Safebooru", "https://safebooru.org/index.php", query, want)),
        # ("Xbooru", booru_search("Xbooru", "https://xbooru.com/index.php", query, want)),
        # ("Realbooru", booru_search("Realbooru", "https://realbooru.com/index.php", query, want)),
        # ("TBIB", booru_search("TBIB", "https://tbib.org/index.php", query, want)),
        # ("HypnoHub", booru_search("HypnoHub", "https://hypnohub.net/post.json", query, want)),
    )
    for u in await collect_search_sources(sources, errors):
        if u not in seen:
            seen.add(u)
            yield u


async def gif_candidates(query: str, want: int, errors: Optional[list[str]] = None) -> AsyncIterator[str]:
    seen = set()
    q = query if "gif" in query.lower() else f"{query} gif"
    sources = (
        ("image search", ddgs_gifs(query, want)),
        ("Bing", bing_images(q, want, gifs_only=True)),
        ("Tenor", tenor_gifs(query, want)),
        ("Wikimedia Commons", commons_search(query, want, gifs_only=True)),
        ("DeviantArt", deviantart_gifs(query, want)),
        # ("Rule34", rule34_gifs(query, want)),
        # ("Gelbooru", booru_search("Gelbooru", "https://gelbooru.com/index.php", query, want, gifs_only=True)),
        # ("Danbooru", booru_search("Danbooru", "https://danbooru.donmai.us/posts.json", query, want, gifs_only=True)),
        # ("e621", booru_search("e621", "https://e621.net/posts.json", query, want, gifs_only=True)),
        # ("Yande.re", booru_search("Yande.re", "https://yande.re/post.json", query, want, gifs_only=True)),
        # ("Konachan", booru_search("Konachan", "https://konachan.com/post.json", query, want, gifs_only=True)),
        # ("Safebooru", booru_search("Safebooru", "https://safebooru.org/index.php", query, want, gifs_only=True)),
        # ("Xbooru", booru_search("Xbooru", "https://xbooru.com/index.php", query, want, gifs_only=True)),
        # ("Realbooru", booru_search("Realbooru", "https://realbooru.com/index.php", query, want, gifs_only=True)),
        # ("TBIB", booru_search("TBIB", "https://tbib.org/index.php", query, want, gifs_only=True)),
        # ("HypnoHub", booru_search("HypnoHub", "https://hypnohub.net/post.json", query, want, gifs_only=True)),
    )
    for u in await collect_search_sources(sources, errors):
        if u not in seen:
            seen.add(u)
            yield u

# ---------------------------------------------------------------- /video search

async def video_candidates(query: str, want: int, errors: Optional[list[str]] = None) -> AsyncIterator[str]:
    sources = (
        # ("Rule34", rule34_videos(query, want)),
        # ("Gelbooru", booru_videos("Gelbooru", "https://gelbooru.com/index.php", query, want)),
        # ("Danbooru", booru_videos("Danbooru", "https://danbooru.donmai.us/posts.json", query, want)),
        # ("e621", booru_videos("e621", "https://e621.net/posts.json", query, want)),
        # ("Yande.re", booru_videos("Yande.re", "https://yande.re/post.json", query, want)),
        # ("Konachan", booru_videos("Konachan", "https://konachan.com/post.json", query, want)),
        # ("Xbooru", booru_videos("Xbooru", "https://xbooru.com/index.php", query, want)),
        # ("Realbooru", booru_videos("Realbooru", "https://realbooru.com/index.php", query, want)),
        # ("TBIB", booru_videos("TBIB", "https://tbib.org/index.php", query, want)),
        # ("HypnoHub", booru_videos("HypnoHub", "https://hypnohub.net/post.json", query, want)),
        # ("Rule34Video", rule34video_videos(query, want)),
        # ("PMVHaven", pmvhaven_videos(query, want)),
        ("YouTube", youtube_videos(query, want)),
    )
    seen: set[str] = set()
    for url in await collect_search_sources(sources, errors):
        if url not in seen:
            seen.add(url)
            yield url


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
                       count="How many unique images to pull (default 1, maximum 20)",
                       timestamp="For YouTube: frame time, e.g. 1:23 or 00:01:23")
async def grab(interaction: discord.Interaction, url: str, count: app_commands.Range[int, 1, 20] = 1,
               timestamp: Optional[str] = None):
    if not await guard(interaction):
        return
    url = url.strip()
    if not url:
        await interaction.response.send_message("Please provide a URL.", ephemeral=True)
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


@bot.tree.command(name="search", description="Search and post SFW images, GIFs, or videos.", guild=GUILD)
@app_commands.default_permissions(administrator=True)
@app_commands.describe(query="What to search for", kind="Images, GIFs, or videos (default Images)",
                       count="How many unique results to post (default 1, maximum 20)")
@app_commands.rename(kind="type")
@app_commands.choices(kind=[app_commands.Choice(name="Images", value="images"),
                             app_commands.Choice(name="GIFs", value="gifs"),
                             app_commands.Choice(name="Videos", value="videos")])
async def search(interaction: discord.Interaction, query: str,
                 kind: Optional[app_commands.Choice[str]] = None,
                 count: app_commands.Range[int, 1, 20] = 1):
    if not await guard(interaction):
        return
    query = query.strip()
    if not query:
        await interaction.response.send_message("Please provide a search query.", ephemeral=True)
        return
    if looks_nsfw(query):
        await interaction.response.send_message("Only SFW searches are allowed.", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    gifs = bool(kind and kind.value == "gifs")
    videos = bool(kind and kind.value == "videos")
    async with lock_for(interaction.channel_id):
        await scan_channel_history(interaction.channel, interaction.channel_id)
        poster = Poster(interaction, int(count), "video" if videos else ("GIF" if gifs else "image"))
        try:
            # Ask for a deeper pool so repeated searches can get past results already posted here.
            want = min(40, max(20, int(count) * 2)) if videos else 100
            source_errors: list[str] = []
            gen = (video_candidates(query, want, source_errors) if videos else
                   gif_candidates(query, want, source_errors) if gifs else
                   image_candidates(query, want, source_errors))
            video_failures = 0
            async for u in gen:
                if poster.done:
                    break
                if videos:
                    if video_failures >= 8:
                        poster.notes.append("Stopped after repeated video download failures.")
                        break
                    before = poster.skipped_bad
                    if await poster.consider_video_url(u):
                        video_failures = 0
                    elif poster.skipped_bad > before:
                        video_failures += 1
                else:
                    await poster.consider_url(u, require_gif=gifs)
            if source_errors:
                poster.notes.extend(f"{error}." for error in source_errors[:4])
                if len(source_errors) > 4:
                    poster.notes.append(f"{len(source_errors) - 4} more sources unavailable.")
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
