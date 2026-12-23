"""Offline tests for the shared library. Run: python -m unittest discover -s scripts/tests"""

import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.cache import JsonCache  # noqa: E402
from lib.errors import SourceError  # noqa: E402
from lib.http import HttpClient, parse_retry_after  # noqa: E402
from lib.ids import ProviderIds  # noqa: E402
from lib.model import ArtOptions, SeasonArt, TitleEntry  # noqa: E402
from lib.naming import sanitize_filename  # noqa: E402
from lib.render import render_entry  # noqa: E402
from lib.writer import artifact_for, write_metadata_file  # noqa: E402


def entry(provider="tvdb", key="1", poster="http://x/p", seasons=(), **kw):
    return TitleEntry(kind="show", provider=provider, key=key, label="Show (2020)",
                      source_url="http://src", poster=poster, seasons=seasons,
                      aliases=ProviderIds(tvdb="1", imdb="tt9").alias_keys("show"), **kw)


class IdsTests(unittest.TestCase):
    def test_preference(self):
        ids = ProviderIds(tmdb="1", imdb="tt2")
        self.assertEqual(ids.preferred("show"), ("imdb", "tt2"))
        self.assertEqual(ids.preferred("movie"), ("tmdb", "1"))
        self.assertIsNone(ProviderIds(tmdb="1").preferred("show", providers=("tvdb", "imdb")))

    def test_movie_aliases_ignore_tvdb(self):
        ids = ProviderIds(tmdb="1", tvdb="2", mediux="3")
        self.assertEqual(ids.alias_keys("movie"), {"tmdb-1", "mediux-3"})
        self.assertEqual(ids.alias_keys("show"), {"tmdb-1", "tvdb-2", "mediux-3"})


class NamingTests(unittest.TestCase):
    def test_sanitize(self):
        self.assertEqual(sanitize_filename('A/B: C?'), "A B C")
        self.assertEqual(sanitize_filename("CON"), "_CON")


class RenderTests(unittest.TestCase):
    def test_posters_only_ignores_extras(self):
        e = entry(backdrop="b", logo="l", seasons=(SeasonArt(1, "s1"),))
        text = render_entry(e, ArtOptions())
        self.assertNotIn("url_background", text)
        self.assertIn('      1:\n        url_poster: "s1"', text)
        self.assertIn("url_background", render_entry(e, ArtOptions(backdrops=True)))


class WriterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "shows").mkdir()

    def write(self, e, opts=ArtOptions(), dry=False):
        return write_metadata_file(artifact_for(e, opts, anime=False), metadata_dir=self.tmp,
                                   dry_run=dry)

    def test_replaces_generated_duplicate(self):
        old = self.write(entry("imdb", "tt9"))
        new = self.write(entry("tvdb", "1"))
        self.assertEqual(new.removed, (old.path,))
        self.assertFalse(old.path.exists())
        self.assertTrue(new.path.exists())
        self.assertEqual(list((self.tmp / "shows").glob("*.tmp")), [])

    def test_repeated_write_replaces_same_file(self):
        first = self.write(entry("tvdb", "1"))
        second = self.write(entry("tvdb", "1"))
        self.assertEqual(second.path, first.path)
        self.assertEqual((second.verb, second.removed), ("updated", ()))
        self.assertEqual(
            [p.name for p in (self.tmp / "shows").glob("*.yml")],
            ["Show (2020) {tvdb-1}.yml"],
        )

    def test_dry_run_touches_nothing(self):
        old = self.write(entry("imdb", "tt9"))
        res = self.write(entry("tvdb", "1"), dry=True)
        self.assertEqual((res.verb, res.removed), ("would write", (old.path,)))
        self.assertTrue(old.path.exists())
        self.assertFalse(res.path.exists())

    def test_keeps_file_with_more_artwork(self):
        old = self.write(entry("imdb", "tt9", backdrop="b"), ArtOptions(backdrops=True))
        res = self.write(entry("tvdb", "1"), ArtOptions())
        self.assertEqual(res.removed, ())
        self.assertTrue(old.path.exists())
        self.assertIn("1 more url_background", res.warnings[0])

    def test_keeps_hand_written_file(self):
        hand = self.tmp / "shows" / "Mine {imdb-tt9}.yml"
        hand.write_text("metadata:\n  tt9:\n    url_poster: x\n")
        res = self.write(entry("tvdb", "1"))
        self.assertTrue(hand.exists())
        self.assertIn("does not look like a generated file", res.warnings[0])


class CacheTests(unittest.TestCase):
    def test_ttl_etag_and_prune(self):
        cache = JsonCache(Path(tempfile.mkdtemp()), ttls={"short:": 10}, default_ttl=None)
        cache.set("short:a", {"x": 1})
        cache.set("forever", "v", etag='"e"')
        self.assertEqual(cache.get("short:a"), {"x": 1})
        self.assertEqual(cache.entry("forever")["etag"], '"e"')
        stale = datetime.now(timezone.utc) + timedelta(seconds=60)
        with mock.patch("lib.cache.datetime") as dt:
            dt.now.return_value = stale
            dt.fromisoformat = datetime.fromisoformat
            self.assertIsNone(cache.get("short:a"))
            self.assertEqual(cache.get("forever"), "v")
            self.assertEqual(cache.prune(), 1)

    def test_disabled(self):
        cache = JsonCache(Path(tempfile.mkdtemp()), enabled=False)
        cache.set("k", 1)
        self.assertIsNone(cache.get("k"))


class FakeResponse:
    def __init__(self, status, headers=None):
        self.status_code, self.headers, self.url, self.reason = status, headers or {}, "http://u", ""


class HttpTests(unittest.TestCase):
    def client(self, **kw):
        return HttpClient(user_agent="t", **kw)

    def test_retry_after_forms(self):
        self.assertEqual(parse_retry_after("7"), 7)
        future = datetime.now(timezone.utc) + timedelta(seconds=30)
        self.assertTrue(25 <= parse_retry_after(format_datetime(future, usegmt=True)) <= 30)
        self.assertIsNone(parse_retry_after("soon"))

    def test_waits_then_succeeds(self):
        c = self.client()
        replies = [FakeResponse(429, {"Retry-After": "2"}), FakeResponse(200)]
        with mock.patch.object(c.session, "get", side_effect=replies), \
                mock.patch("lib.http.time.sleep") as sleep:
            self.assertEqual(c.get("http://u").status_code, 200)
        sleep.assert_called_once_with(2)

    def test_gives_up_when_wait_too_long(self):
        c = self.client(max_wait=5)
        with mock.patch.object(c.session, "get", return_value=FakeResponse(503, {"Retry-After": "99"})):
            with self.assertRaises(SourceError) as ctx:
                c.get("http://u")
        self.assertEqual(ctx.exception.code, "service.unavailable")

    def test_status_handling(self):
        c = self.client()
        with mock.patch.object(c.session, "get", return_value=FakeResponse(404)):
            self.assertEqual(c.get("http://u", allow_statuses=(404,)).status_code, 404)
            self.assertEqual(c.get("http://u", raise_for_status=False).status_code, 404)
            with self.assertRaises(SourceError) as ctx:
                c.get("http://u")
        self.assertTrue(ctx.exception.is_missing)

    def test_delay_applied(self):
        c = self.client(delay=0.5)
        with mock.patch.object(c.session, "get", return_value=FakeResponse(200)), \
                mock.patch("lib.http.time.sleep") as sleep:
            c.get("http://u")
        sleep.assert_called_once_with(0.5)


if __name__ == "__main__":
    unittest.main()
