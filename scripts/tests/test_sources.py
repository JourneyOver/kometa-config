"""Offline tests for the Mediux and TPDb parsers and the Mediux CLI end to end."""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.errors import SourceError, UserError  # noqa: E402
from lib.mediux import cli as mediux_cli  # noqa: E402
from lib.mediux.models import SetRef, title_from_set  # noqa: E402
from lib.tpdb.scrape import parse_set_page, parse_target, split_season  # noqa: E402

IMG = lambda i: {"id": f"i{i}", "extension": "JPG"}  # noqa: E731
SHOW_SET = {
    "kind": "showSet", "title": "S",
    "show": {"id": 10, "title": "Cool Show", "firstAirDate": "2020-01-01", "poster": IMG(1),
             "seasons": [{"seasonNumber": 1, "poster": IMG(2),
                          "episodes": [{"episodeNumber": 1, "titlecard": IMG(3)}, {"episodeNumber": 2}]}]},
}
SHOW_DETAIL = {"title": "Cool Show", "externalIds": {"tmdb": 1, "tvdb": 2, "imdb": "tt3"}}


class FakeMediux:
    def __init__(self, **_):
        pass

    def fetch_set(self, set_id):
        return SetRef("show", SHOW_SET)

    def title_detail(self, kind, mediux_id):
        return SHOW_DETAIL


class MediuxTests(unittest.TestCase):
    def test_parse_target(self):
        self.assertEqual(mediux_cli.parse_target("https://mediux.pro/sets/13032/").url,
                         "https://mediux.io/sets/13032")
        self.assertEqual(mediux_cli.parse_target("13032").set_id, "13032")
        with self.assertRaises(UserError):
            mediux_cli.parse_target("https://theposterdb.com/set/1")

    def test_title_parsing_drops_episodes_without_titlecards(self):
        title = title_from_set(SetRef("show", SHOW_SET))
        self.assertEqual(title.label, "Cool Show (2020)")
        self.assertEqual(title.titlecards, 1)
        self.assertEqual(title.poster, "https://img.mediux.io/assets/original/i1.jpg")

    def test_main_writes_and_dry_run_does_not(self):
        out = Path(tempfile.mkdtemp())
        with mock.patch.object(mediux_cli, "MediuxClient", FakeMediux), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(mediux_cli.main(["1", "--dry-run", "--metadata-dir", str(out)]), 0)
            self.assertEqual(list(out.rglob("*.yml")), [])
            self.assertEqual(mediux_cli.main(["1", "--titlecards", "--metadata-dir", str(out)]), 0)
        (path,) = out.rglob("*.yml")
        self.assertEqual(path.parent.name, "shows")
        self.assertEqual(path.name, "Cool Show (2020) {tvdb-2}.yml")
        self.assertIn('          1:\n            url_poster: "https://img.mediux.io/assets/original/i3.jpg"',
                      path.read_text())

    def test_failed_set_gives_exit_1_and_continues(self):
        class Broken(FakeMediux):
            def fetch_set(self, set_id):
                if set_id == "1":
                    raise SourceError("boom")
                return super().fetch_set(set_id)

        out = Path(tempfile.mkdtemp())
        err = io.StringIO()
        with mock.patch.object(mediux_cli, "MediuxClient", Broken), contextlib.redirect_stderr(err):
            code = mediux_cli.main(["1", "2", "--metadata-dir", str(out)])
        self.assertEqual(code, 1)
        self.assertIn("[error] boom", err.getvalue())
        self.assertEqual(len(list(out.rglob("*.yml"))), 1)

    def test_repeated_target_replaces_same_file(self):
        out = Path(tempfile.mkdtemp())
        err = io.StringIO()
        with mock.patch.object(mediux_cli, "MediuxClient", FakeMediux), \
                contextlib.redirect_stderr(err):
            self.assertEqual(mediux_cli.main(["1", "1", "--metadata-dir", str(out)]), 0)
        (path,) = out.rglob("*.yml")
        self.assertEqual(path.name, "Cool Show (2020) {tvdb-2}.yml")
        self.assertNotIn("removed duplicate", err.getvalue())


ROW = "row d-flex flex-wrap m-0 w-100 mx-n1 mt-n1"


def card(pid, kind, title, tid):
    return (f'<div class="overlay rounded-poster" data-poster-id="{pid}" data-poster-type="{kind}">'
            f'<p class="p-0 mb-1 text-break">{title}</p><a href="/posters/{tid}" title="{kind}">x</a></div>')


class TpdbTests(unittest.TestCase):
    def test_parse_target(self):
        self.assertEqual(parse_target("theposterdb.com/set/11318").url, "https://theposterdb.com/set/11318")
        for bad in ("https://theposterdb.com/posters/5", "https://mediux.io/sets/1", "https://x.test/"):
            with self.assertRaises(UserError):
                parse_target(bad)

    def test_split_season(self):
        self.assertEqual(split_season("Show (2020) - Season 3"), ("Show (2020)", 3))
        self.assertEqual(split_season("Show - Specials"), ("Show", 0))
        self.assertEqual(split_season("Show"), ("Show", None))

    def test_set_page_with_additional_set(self):
        extra = ('<div class="mt-4"><p class="h2">Additional Set - Bonus</p>'
                 '<a href="/set/2">View All</a>'
                 f'<div class="{ROW}">{card(9, "movie", "Bonus (2022)", 7)}</div></div>')
        html = (f'<p id="set-title"><a href="/posters/1">My Set</a> by <a href="/user/zed">zed</a></p>'
                f'<div class="{ROW}">{card(1, "season", "Show (2020) - Season 1", 5)}</div>{extra}')
        page = parse_set_page(html, "https://theposterdb.com/set/1")
        self.assertEqual((page.title, page.creator), ("My Set", "zed"))
        (cover,) = page.primary_cards
        self.assertEqual((cover.kind, cover.season, cover.year), ("show", 1, 2020))
        (more,) = page.additional
        self.assertEqual((more.label, more.set_id, len(more.cards)), ("Bonus", "2", 1))

    def test_not_a_set_page(self):
        with self.assertRaises(UserError):
            parse_set_page("<html></html>", "https://theposterdb.com/set/1")


if __name__ == "__main__":
    unittest.main()
