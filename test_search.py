"""Offline checks for the /search sources, safe search, and upload batching."""
import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

import bot

DISABLED_FUNCTIONS = ("rule34_images", "rule34_gifs", "rule34_videos", "booru_search", "booru_videos",
                      "rule34video_videos", "pmvhaven_videos")
GENERAL_FUNCTIONS = ("ddgs_images", "ddgs_gifs", "bing_images", "commons_search", "tenor_gifs",
                     "deviantart_images", "deviantart_gifs", "youtube_videos")


class FakeResponse:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    async def text(self):
        return self.body

    async def json(self, content_type=None):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, handler):
        self.handler, self.calls = handler, []

    def get(self, url, params=None, headers=None):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        return self.handler(url, params or {})


def with_session(fake, coro_fn):
    async def session():
        return fake
    with mock.patch.object(bot, "session", session):
        return asyncio.run(coro_fn())


def png_bytes(color):
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, "PNG")
    return buf.getvalue()


class Sink:
    def __init__(self):
        self.files, self.messages = [], []

    async def send(self, content=None, files=None, **kwargs):
        if files:
            self.files.append(files)
        if content:
            self.messages.append(content)


def fake_interaction(sink):
    async def defer(**kwargs):
        pass

    class Channel:
        send = staticmethod(sink.send)

        async def history(self, limit=0):
            return
            yield

    return SimpleNamespace(user=SimpleNamespace(id=1), channel=Channel(), channel_id=7, command=None,
                           response=SimpleNamespace(defer=defer, send_message=sink.send), followup=sink)


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = bot.PostedDB(Path(self.tmp.name) / "posted.db")
        patches = [mock.patch.object(bot, "db", self.db), mock.patch.object(bot, "ALLOWED_USER_ID", 1),
                   mock.patch.object(bot, "BATCH_PAUSE", 0), mock.patch.object(bot, "scanned_channels", set()),
                   mock.patch.object(bot, "channel_locks", {})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.db.conn.close)

    def test_disabled_sources_are_never_called(self):
        disabled = {name: mock.AsyncMock(return_value=["https://disabled.example/a.jpg"]) for name in DISABLED_FUNCTIONS}
        general = {name: mock.AsyncMock(return_value=[f"https://example.com/{name}.png"]) for name in GENERAL_FUNCTIONS}
        fetched = []

        async def fake_fetch(url, *args, **kwargs):
            fetched.append(url)
            return png_bytes((len(fetched), 0, 0)), "image/png", url

        async def fake_video(url):
            fetched.append(url)
            return b"\x00\x00\x00\x18ftypisom" + url.encode()

        async def run():
            for kind in ("images", "gifs", "videos"):
                sink = Sink()
                await bot.search.callback(fake_interaction(sink), "cat", SimpleNamespace(value=kind), 5)
                self.assertFalse(any("Search failed" in m for m in sink.messages), sink.messages)

        with mock.patch.multiple(bot, **disabled, **general), \
                mock.patch.object(bot, "safe_fetch", fake_fetch), \
                mock.patch.object(bot, "download_external_video", fake_video):
            asyncio.run(run())
        for name, fn in disabled.items():
            fn.assert_not_called()
        for name, fn in general.items():
            self.assertTrue(fn.called, name)
        self.assertTrue(fetched)
        self.assertFalse(any("disabled.example" in u for u in fetched))

    def test_nsfw_query_is_refused(self):
        sink = Sink()
        with mock.patch.object(bot, "image_candidates") as candidates:
            asyncio.run(bot.search.callback(fake_interaction(sink), "nsfw cat", None, 1))
        candidates.assert_not_called()
        self.assertEqual(sink.messages, ["Only SFW searches are allowed."])

    def test_looks_nsfw(self):
        self.assertTrue(bot.looks_nsfw("https://example.com/nude_photo.jpg"))
        self.assertTrue(bot.looks_nsfw("https://cdn.donmai.us/original/a.jpg"))
        self.assertFalse(bot.looks_nsfw("https://example.com/cat.jpg", "A cat"))

    def test_ddgs_uses_safe_search(self):
        client = mock.Mock()
        client.images.return_value = [{"image": "https://example.com/cat.gif", "title": "cat"},
                                      {"image": "https://example.com/x.jpg", "title": "nsfw"}]
        with mock.patch.object(bot, "ddgs_client", return_value=client):
            self.assertEqual(asyncio.run(bot.ddgs_images("cat", 10)), ["https://example.com/cat.gif"])
            self.assertEqual(asyncio.run(bot.ddgs_gifs("cat", 10)), ["https://example.com/cat.gif"])
        for call in client.images.call_args_list:
            self.assertEqual(call.kwargs["safesearch"], "on")

    def test_ddgs_engine_patches(self):
        from ddgs.engines.bing_images import BingImages
        from ddgs.engines.duckduckgo_images import DuckduckgoImages
        bot.ddgs_client()
        self.assertNotIn("Connection", DuckduckgoImages.headers_update)
        payload = BingImages.build_payload(None, "cat", "us-en", "on", None)
        self.assertEqual(payload["adlt"], "strict")

    def test_bing_safe_search_and_pagination_stop(self):
        meta = json.dumps({"murl": "https://example.com/cat.jpg", "t": "cat"}).replace('"', "&quot;")
        fake = FakeSession(lambda url, params: FakeResponse(f'<a class="iusc" m="{meta}"></a>'))
        self.assertEqual(with_session(fake, lambda: bot.bing_images("cat", 100)), ["https://example.com/cat.jpg"])
        self.assertEqual(len(fake.calls), 2)
        _, params, headers = fake.calls[0]
        self.assertEqual(params["adlt"], "strict")
        self.assertIn("ADLT=STRICT", headers["Cookie"])

    def test_commons_falls_back_to_rest_and_thumbnails(self):
        page = {"title": "File:Cat.jpg", "imageinfo": [{
            "url": "https://upload.wikimedia.org/cat.jpg", "mime": "image/jpeg", "size": bot.MAX_BYTES + 1,
            "thumburl": "https://thumb.wikimedia.org/1920px-cat.jpg?utm_source=x"}]}

        def handler(url, params):
            if "rest.php" in url:
                return FakeResponse({"pages": [{"id": 1, "key": "File:Cat.jpg"}]})
            if "generator" in params:
                return FakeResponse({"error": {"code": "cirrussearch-too-busy-error"}})
            return FakeResponse({"query": {"pages": {"1": page}}})

        with mock.patch.object(bot.asyncio, "sleep", mock.AsyncMock()):
            urls = with_session(FakeSession(handler), lambda: bot.commons_search("cat", 10))
        self.assertEqual(urls, ["https://thumb.wikimedia.org/1920px-cat.jpg"])

    def test_tenor_picks_one_safe_gif(self):
        store = {"universal": {"search": {"results": [
            {"id": "1", "h1_title": "Cat", "tags": ["cat"], "media_formats": {
                "gif": {"url": "https://media.tenor.com/a/big.gif", "size": bot.MAX_BYTES + 1},
                "mediumgif": {"url": "https://media.tenor.com/a/mid.gif", "size": 100}}},
            {"id": "2", "h1_title": "nsfw", "media_formats": {"gif": {"url": "https://media.tenor.com/b.gif"}}},
        ]}}}
        page = f'<script id="store-cache" type="text/x-cache">{json.dumps(store)}</script>'
        self.assertEqual(bot.tenor_results(page), ["https://media.tenor.com/a/mid.gif"])

    def test_deviantart_fullview_and_mature_filter(self):
        def deviation(name, mature=False):
            return {"title": name, "isMature": mature, "media": {
                "baseUri": f"https://images-wixmp-1.wixmp.com/f/x/{name}.gif", "prettyName": name,
                "token": ["a", "b"], "types": [{"t": "fullview", "r": 1, "f": 100}]}}
        state = {"d": {"1": deviation("cat"), "2": deviation("dog", mature=True)}}
        page = f"window.__INITIAL_STATE__ = JSON.parse({json.dumps(json.dumps(state))});"
        self.assertEqual(bot.deviantart_media_urls(page, gifs_only=True),
                         ["https://images-wixmp-1.wixmp.com/f/x/cat.gif?token=b"])

    def test_youtube_flat_entries(self):
        seen = {}

        class FakeYDL:
            def __init__(self, options):
                seen.update(options)
                self.cookiejar = mock.Mock()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, *args, **kwargs):
                return {"entries": [
                    {"id": "aaaaaaaaaaa", "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa", "duration": 90},
                    {"id": "bbbbbbbbbbb", "url": "https://www.youtube.com/watch?v=bbbbbbbbbbb", "duration": 20},
                    {"id": "ccccccccccc", "url": "https://www.youtube.com/watch?v=ccccccccccc", "title": "nsfw"},
                    {"id": "ddddddddddd", "url": "https://www.youtube.com/watch?v=ddddddddddd", "duration": 3600},
                ]}

        with mock.patch("yt_dlp.YoutubeDL", FakeYDL):
            urls = asyncio.run(bot.youtube_videos("cat", 5))
        self.assertEqual(urls, ["https://www.youtube.com/watch?v=bbbbbbbbbbb",
                                "https://www.youtube.com/watch?v=aaaaaaaaaaa"])
        self.assertEqual(seen["http_headers"]["YouTube-Restrict"], "Strict")

    def test_video_format_selector(self):
        import yt_dlp
        with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
            selector = ydl.build_format_selector(bot.VIDEO_FORMAT)
            fmt = {"format_id": "1", "url": "https://e.com/v.mp4", "ext": "mp4", "filesize_approx": 1000,
                   "vcodec": "avc1", "acodec": "mp4a"}
            picked = list(selector({"formats": [fmt], "has_merged_format": True, "incomplete_formats": False}))
            self.assertEqual(picked[0]["format_id"], "1")

    def test_batches_respect_byte_limit(self):
        sink = Sink()
        poster = bot.Poster(fake_interaction(sink), 10, "image")

        async def run():
            for i in range(4):
                await poster.add_to_batch(bot.Media(b"x" * (7 * 1024 * 1024), f"{i}.png", f"u{i}", f"s{i}"))
            await poster.flush()

        asyncio.run(run())
        self.assertEqual([len(f) for f in sink.files], [2, 2])


if __name__ == "__main__":
    unittest.main()
