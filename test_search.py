"""Offline checks for the /search parsing and filtering code."""
import asyncio
import json
import unittest
from unittest import mock

import bot


class FakeResponse:
    def __init__(self, body, status=200):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.status = status

    async def read(self):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, body, status=200):
        self.body, self.status, self.calls = body, status, []

    def get(self, url, params=None, headers=None):
        self.calls.append((url, dict(params or {})))
        return FakeResponse(self.body, self.status)


def search(fake, endpoint, **kwargs):
    async def session():
        return fake
    with mock.patch.object(bot, "session", session):
        return asyncio.run(bot.booru_search("Test", endpoint, "cat", kwargs.pop("want", 40), **kwargs))


class SearchTests(unittest.TestCase):
    def test_dapi_sites_get_api_params(self):
        fake = FakeSession([{"file_url": "https://img.xbooru.com/a.jpg", "tags": "cat"}])
        self.assertEqual(search(fake, "https://xbooru.com/index.php"), ["https://img.xbooru.com/a.jpg"])
        self.assertEqual(fake.calls[0][1]["page"], "dapi")

    def test_e621_current_format_and_limit(self):
        post = {"files": {"meta": {"size": 100}, "original": {"url": "https://static1.e621.net/a.mp4"}},
                "tags": ["cat"]}
        fake = FakeSession([post])
        urls = search(fake, "https://e621.net/posts.json", want=600, videos_only=True)
        self.assertEqual(urls, ["https://static1.e621.net/a.mp4"])
        self.assertEqual(fake.calls[0][1]["limit"], "320")

    def test_gelbooru_post_key_and_credentials(self):
        fake = FakeSession({"post": [{"file_url": "https://img.gelbooru.com/a.png", "tags": "cat"}]})
        with mock.patch.dict(bot.BOORU_CREDENTIALS, {"gelbooru.com": ("key", "1")}):
            self.assertEqual(search(fake, "https://gelbooru.com/index.php"), ["https://img.gelbooru.com/a.png"])
        self.assertEqual(fake.calls[0][1]["api_key"], "key")

    def test_missing_credentials_and_error_strings(self):
        with mock.patch.dict(bot.BOORU_CREDENTIALS, {"api.rule34.xxx": ("", "")}):
            with self.assertRaises(RuntimeError):
                search(FakeSession([]), "https://api.rule34.xxx/index.php")
        with self.assertRaises(RuntimeError):
            search(FakeSession("Missing authentication."), "https://xbooru.com/index.php")
        self.assertEqual(search(FakeSession(b""), "https://safebooru.org/index.php"), [])

    def test_kind_filtering_and_oversized_fallback(self):
        posts = [
            {"file_url": "https://cdn.donmai.us/a.mp4", "file_size": 10},
            {"file_url": "https://cdn.donmai.us/b.png", "file_size": bot.MAX_BYTES + 1,
             "large_file_url": "https://cdn.donmai.us/sample-b.jpg"},
            {"file_url": "https://cdn.donmai.us/c.gif", "file_size": 10},
            {"source": "https://example.com/page"},
        ]
        fake = FakeSession(posts)
        self.assertEqual(search(fake, "https://danbooru.donmai.us/posts.json"),
                         ["https://cdn.donmai.us/sample-b.jpg", "https://cdn.donmai.us/c.gif"])
        self.assertEqual(search(fake, "https://danbooru.donmai.us/posts.json", gifs_only=True),
                         ["https://cdn.donmai.us/c.gif"])
        self.assertEqual(search(fake, "https://danbooru.donmai.us/posts.json", videos_only=True),
                         ["https://cdn.donmai.us/a.mp4"])

    def test_blocked_tags(self):
        fake = FakeSession([{"file_url": "https://img.xbooru.com/a.jpg", "tags": "cat loli"}])
        self.assertEqual(search(fake, "https://xbooru.com/index.php"), [])

    def test_deviantart_fullview_gif(self):
        state = {"d": {"media": {"baseUri": "https://images-wixmp-1.wixmp.com/f/x/y.gif", "prettyName": "y",
                                 "token": ["a", "b"], "types": [{"t": "fullview", "r": 1, "f": 100}]}}}
        page = f"window.__INITIAL_STATE__ = JSON.parse({json.dumps(json.dumps(state))});"
        self.assertEqual(bot.deviantart_media_urls(page, gifs_only=True),
                         ["https://images-wixmp-1.wixmp.com/f/x/y.gif?token=b"])

    def test_youtube_flat_entries(self):
        class FakeYDL:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def extract_info(self, *a, **k):
                return {"entries": [{"id": "abc", "url": "https://www.youtube.com/watch?v=abc", "duration": 30}]}
        with mock.patch("yt_dlp.YoutubeDL", FakeYDL):
            self.assertEqual(asyncio.run(bot.youtube_videos("cat", 5)), ["https://www.youtube.com/watch?v=abc"])

    def test_video_format_selector_parses(self):
        import yt_dlp
        with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
            selector = ydl.build_format_selector(bot.VIDEO_FORMAT)
            fmt = {"format_id": "1", "url": "https://e.com/v.mp4", "ext": "mp4", "filesize_approx": 1000,
                   "vcodec": "avc1", "acodec": "mp4a"}
            picked = list(selector({"formats": [fmt], "has_merged_format": True, "incomplete_formats": False}))
            self.assertEqual(picked[0]["format_id"], "1")


if __name__ == "__main__":
    unittest.main()
