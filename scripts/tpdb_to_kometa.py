#!/usr/bin/env python3
"""
tpdb_to_kometa.py

Turn a ThePosterDB (TPDb) set into Kometa metadata YAML files inside a Kometa
config.

TPDb has no public API, so this script reads the public set pages. The primary
poster grid is always read. With --additional-content, each "Additional Set"
linked from the page is read as well, so a page such as
https://theposterdb.com/set/11318 can include its related sets instead of only
the main "Marvel Television" grid.

Each poster card links to a TPDb title page, which carries the title's TMDb ID.
Movies are keyed by that TMDb ID. Shows are keyed by TVDb or IMDb, because Kometa
matches show metadata by those IDs. When TPDb or TMDb does not expose the ID
Kometa needs, the Mediux public API is asked for the title's provider IDs (it
mirrors TMDB's IDs and needs no key); failing that, an IMDb ID is resolved from
IMDb's title search and TVMaze.

Collection cards are not written as Kometa collection files. Collection artwork
is skipped, matching the current Mediux helper; only movie and show metadata
files are produced.

Output follows mediux_to_kometa.py:

    <Title> (<Year>) {<provider>-<id>}.yml

in data/metadata/movies/ and data/metadata/shows/ (or anime-movies/ and anime/
with --anime). Pass --dry-run to see the paths without writing anything.

A title whose provider ID was resolved on an earlier run under another provider
(for example an IMDb-keyed file from before Mediux supplied its TVDb ID) has that
old generated file removed when the new file is written, so one title does not
end up with two metadata files. Pass --dry-run to see which files would go.

Usage:
    python scripts/tpdb_to_kometa.py https://theposterdb.com/set/11318
    python scripts/tpdb_to_kometa.py 11318 --additional-content
    python scripts/tpdb_to_kometa.py https://theposterdb.com/set/11318 --dry-run
    python scripts/tpdb_to_kometa.py 11318 --additional-content --anime

Requires:
    pip install requests beautifulsoup4

ThePosterDB's terms do not permit automated scraping. Use this for your own
library, keep the request delay, and prefer a downloaded set where possible.
Responses are cached under the user cache directory; stale entries are pruned at
startup, and --no-cache disables the cache entirely.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import textwrap
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

try:
    import requests
except ImportError:  # pragma: no cover - dependency error path
    sys.exit("Error: the 'requests' library is required. Install it with: pip install requests")

try:
    from bs4 import BeautifulSoup, Tag
except ImportError:  # pragma: no cover - dependency error path
    sys.exit(
        "Error: the 'beautifulsoup4' library is required. "
        "Install it with: pip install beautifulsoup4"
    )

# Filename sanitising, YAML helpers and duplicate handling are shared with
# mediux_to_kometa.py.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.kometa_metadata import (  # noqa: E402
    Artifact,
    NoArtworkError,
    UserError,
    comment,
    default_metadata_dir,
    info,
    provider_alias_keys,
    provider_filename,
    quoted,
    user_cache_dir,
    write_metadata_artifacts,
)

__version__ = "1.1.0"

SITE_BASE = "https://theposterdb.com"
TMDB_BASE = "https://www.themoviedb.org"
MEDIUX_BASE = "https://api.mediux.io"
TVMAZE_BASE = "https://api.tvmaze.com"
IMDB_SUGGEST = "https://v3.sg.media-imdb.com/suggestion/x"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 "
    f"kometa-tpdb-to-yaml/{__version__}"
)

REQUEST_TIMEOUT = 30
MAX_RETRY_WAIT = 60
MAX_ATTEMPTS = 3
DEFAULT_DELAY = 0.75

SET_CACHE_TTL = 12 * 60 * 60
TITLE_CACHE_TTL = 7 * 24 * 60 * 60
EXTERNAL_CACHE_TTL = 7 * 24 * 60 * 60

SHOW_QIDS = {"tvSeries", "tvMiniSeries", "tvSpecial", "tvMovie", "tvShort"}
MOVIE_QIDS = {"movie", "tvMovie", "short", "video"}

ROW_CLASS = ["row", "d-flex", "flex-wrap", "m-0", "w-100", "mx-n1", "mt-n1"]

RE_SET_ID_IN_URL = re.compile(r"/set/(\d+)")
RE_POSTER_ID_IN_URL = re.compile(r"/(?:poster|posters)/(\d+)")
RE_DIGITS = re.compile(r"\d+")
RE_YEAR_SUFFIX = re.compile(r"\s*\((\d{4})\)\s*$")
RE_SEASON_SUFFIX = re.compile(
    r"^(?P<base>.+?)\s+-\s+(?:Season\s+(?P<season>\d+)|(?P<specials>Specials))\s*$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class TpdbError(RuntimeError):
    """A failed HTTP request."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Cache and HTTP client
# ---------------------------------------------------------------------------


def default_cache_dir() -> Path:
    return user_cache_dir("TPDB_CACHE_DIR", "tpdb-scrape-cache")


class Cache:
    """Small JSON cache with a per-entry time to live."""

    def __init__(self, directory: Path, *, enabled: bool = True) -> None:
        self.directory = directory
        self.enabled = enabled

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return self.directory / f"{digest}.json"

    def get_payload(self, key: str, ttl: int) -> dict | None:
        """Return the whole cache entry, including its ETag, or None."""
        if not self.enabled:
            return None
        try:
            payload = json.loads(self._path(key).read_text("utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("version") != 3 or payload.get("key") != key:
            return None
        try:
            fetched_at = datetime.fromisoformat(payload["fetchedAt"])
        except (KeyError, TypeError, ValueError):
            return None
        if datetime.now(timezone.utc) - fetched_at > timedelta(seconds=ttl):
            return None
        return payload

    def get(self, key: str, ttl: int) -> object | None:
        payload = self.get_payload(key, ttl)
        return payload.get("data") if payload is not None else None

    def set(self, key: str, data: object, *, etag: str | None = None) -> None:
        if not self.enabled:
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 3,
                "key": key,
                "fetchedAt": datetime.now(timezone.utc).isoformat(),
                "data": data,
            }
            if etag:
                payload["etag"] = etag
            path = self._path(key)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
            os.replace(temp, path)
        except OSError:
            pass

    @staticmethod
    def _ttl_for_key(key: str) -> int:
        if key.startswith("set:"):
            return SET_CACHE_TTL
        if key.startswith("title:"):
            return TITLE_CACHE_TTL
        return EXTERNAL_CACHE_TTL

    def prune(self) -> int:
        """Delete cache files that are past their TTL or unreadable."""
        if not self.enabled:
            return 0
        try:
            paths = list(self.directory.glob("*.json"))
        except OSError:
            return 0

        now = datetime.now(timezone.utc)
        removed = 0
        for path in paths:
            stale = True
            try:
                payload = json.loads(path.read_text("utf-8"))
                if payload.get("version") != 3:
                    raise ValueError("old cache version")
                fetched_at = datetime.fromisoformat(str(payload["fetchedAt"]))
                if fetched_at.tzinfo is None:
                    fetched_at = fetched_at.replace(tzinfo=timezone.utc)
                ttl = self._ttl_for_key(str(payload.get("key") or ""))
                stale = now - fetched_at > timedelta(seconds=ttl)
            except (OSError, KeyError, TypeError, ValueError):
                stale = True
            if stale:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed


class HttpClient:
    """Requests session with polite delay and Retry-After handling."""

    def __init__(
        self,
        *,
        delay: float = DEFAULT_DELAY,
        timeout: int = REQUEST_TIMEOUT,
        verbose: bool = False,
    ) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        self.delay = max(0.0, delay)
        self.timeout = timeout
        self.verbose = verbose

    def _log(self, message: str) -> None:
        if self.verbose:
            print(f"[tpdb] {message}", file=sys.stderr)

    @staticmethod
    def _retry_delay(response: requests.Response) -> int | None:
        value = response.headers.get("Retry-After")
        if not value:
            return None
        value = value.strip()
        if value.isdigit():
            return int(value)
        return None

    def get(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        allow_statuses: tuple[int, ...] = (),
    ) -> requests.Response:
        response: requests.Response | None = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = self.session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                )
            except requests.Timeout:
                raise TpdbError(f"Request timed out after {self.timeout}s: {url}")
            except requests.RequestException as exc:
                raise TpdbError(f"Could not reach {url}: {exc}")

            self._log(f"GET {response.url} -> {response.status_code}")

            if response.status_code in {429, 503}:
                wait = self._retry_delay(response)
                if wait is None or wait > MAX_RETRY_WAIT or attempt == MAX_ATTEMPTS:
                    hint = (
                        f"Retry-After was {wait}s."
                        if wait is not None
                        else "No Retry-After header was returned."
                    )
                    raise TpdbError(
                        f"Rate limited or unavailable ({response.status_code}): {url}. {hint}",
                        status=response.status_code,
                    )
                self._log(f"waiting {wait}s as requested")
                time.sleep(wait)
                continue

            if self.delay:
                time.sleep(self.delay)

            if response.status_code >= 400 and response.status_code not in allow_statuses:
                raise TpdbError(
                    f"Request failed ({response.status_code}): {response.url}",
                    status=response.status_code,
                )
            return response

        if response is None:  # pragma: no cover - loop always sets it or raises
            raise TpdbError(f"No response from {url}")
        raise TpdbError(f"Could not fetch {url}", status=response.status_code)


# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    set_id: str
    url: str


def parse_target(value: str) -> Target:
    """Accept a TPDb set URL or a bare set ID."""
    value = value.strip()
    if not value:
        raise UserError("Empty set URL.")

    if RE_DIGITS.fullmatch(value):
        return Target(value, f"{SITE_BASE}/set/{value}")

    parsed = urlparse(value if "://" in value else f"https://{value}")
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")

    if host in {"theposterdb.com", "www.theposterdb.com"}:
        match = RE_SET_ID_IN_URL.fullmatch(path)
        if match:
            return Target(match.group(1), f"{SITE_BASE}/set/{match.group(1)}")
        if RE_POSTER_ID_IN_URL.fullmatch(path):
            raise UserError(
                "That is a poster page, not a set page.\n"
                "Open the set from the poster and use its /set/XXXXX URL."
            )
        raise UserError(
            f"Not a TPDb set URL: {value}\n"
            "Expected https://theposterdb.com/set/XXXXX"
        )

    if "mediux.io" in host or "mediux.pro" in host:
        raise UserError("Mediux sets are handled by mediux_to_kometa.py.")

    raise UserError(
        f"Unsupported URL: {value}\n"
        "Use a TPDb set URL such as https://theposterdb.com/set/11318"
    )


# ---------------------------------------------------------------------------
# Set page model and parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Card:
    poster_id: str
    kind: str  # movie, show, collection
    title: str
    display_title: str
    search_title: str
    year: int | None
    season: int | None
    page_url: str
    tpdb_title_id: str
    poster_url: str
    source_url: str


@dataclass(frozen=True)
class AdditionalSet:
    label: str
    set_id: str
    url: str
    cards: tuple[Card, ...]


@dataclass(frozen=True)
class SetPage:
    title: str
    creator: str | None
    url: str
    primary_cards: tuple[Card, ...]
    additional: tuple[AdditionalSet, ...]


def split_season(title: str) -> tuple[str, int | None]:
    match = RE_SEASON_SUFFIX.match(title)
    if not match:
        return title.strip(), None
    if match.group("season"):
        season = int(match.group("season"))
    else:
        season = 0
    return match.group("base").strip(), season


def parse_year(title: str) -> int | None:
    match = RE_YEAR_SUFFIX.search(title)
    return int(match.group(1)) if match else None


def strip_year(title: str) -> str:
    return RE_YEAR_SUFFIX.sub("", title).strip()


def parse_cards(container: Tag, source_url: str) -> list[Card]:
    cards: list[Card] = []
    for element in container.select("div.overlay.rounded-poster"):
        poster_id = element.get("data-poster-id")
        kind = (element.get("data-poster-type") or "").lower()
        title_element = element.select_one("p.p-0.mb-1.text-break")
        title = title_element.get_text(" ", strip=True) if title_element else ""
        if not poster_id or not title:
            continue

        page_link = None
        for link in element.select('a[href*="/posters/"]'):
            if not RE_POSTER_ID_IN_URL.search(link.get("href", "")):
                continue
            if (link.get("title") or "").lower() == kind:
                page_link = link
                break
            if page_link is None:
                page_link = link
        if page_link is None:
            continue
        page_match = RE_POSTER_ID_IN_URL.search(page_link.get("href", ""))
        if not page_match:
            continue

        if kind == "season":
            kind = "show"
        base_title, season = split_season(title)
        year = parse_year(base_title)
        cards.append(
            Card(
                poster_id=str(poster_id),
                kind=kind,
                title=title,
                display_title=base_title,
                search_title=strip_year(base_title),
                year=year,
                season=season,
                page_url=f"{SITE_BASE}/posters/{page_match.group(1)}",
                tpdb_title_id=page_match.group(1),
                poster_url=f"{SITE_BASE}/api/assets/{poster_id}",
                source_url=source_url,
            )
        )
    return cards


def parse_set_page(html: str, url: str) -> SetPage:
    soup = BeautifulSoup(html, "html.parser")

    title = ""
    creator = None
    title_element = soup.find(id="set-title")
    if title_element is not None:
        title_link = title_element.find("a", href=re.compile(r"/posters/"))
        if title_link is not None:
            title = title_link.get_text(" ", strip=True)
        else:
            title = title_element.get_text(" ", strip=True).split(" by ", 1)[0]
        user_link = title_element.find("a", href=re.compile(r"/user/"))
        if user_link is not None:
            creator = user_link.get_text(" ", strip=True)

    rows = [
        row
        for row in soup.find_all("div", class_=ROW_CLASS)
        if row.select_one("div.overlay.rounded-poster")
    ]
    primary_rows = [row for row in rows if row.find_parent("div", class_="mt-4") is None]
    if not primary_rows:
        raise UserError(
            "Could not find the set's primary poster grid. "
            "TPDb may have changed its page layout, or the page is not a set page."
        )
    primary_cards = tuple(parse_cards(primary_rows[0], url))

    additional: list[AdditionalSet] = []
    seen_sets: set[str] = set()
    primary_match = RE_SET_ID_IN_URL.search(url)
    primary_set_id = primary_match.group(1) if primary_match else None
    for block in soup.find_all("div", class_="mt-4"):
        heading = block.find("p", class_="h2")
        if heading is None:
            continue
        heading_text = heading.get_text(" ", strip=True)
        if not heading_text.startswith("Additional Set - "):
            continue

        set_links = [
            link
            for link in block.find_all("a", href=RE_SET_ID_IN_URL)
            if RE_SET_ID_IN_URL.search(link.get("href", ""))
        ]
        if not set_links:
            continue
        view_all = next(
            (
                link
                for link in set_links
                if "view all" in link.get_text(" ", strip=True).casefold()
            ),
            None,
        )
        if view_all is not None:
            set_link = view_all
        else:
            other_links = [
                link
                for link in set_links
                if RE_SET_ID_IN_URL.search(link.get("href", "")).group(1)
                != primary_set_id
            ]
            set_link = other_links[-1] if other_links else set_links[-1]
        set_match = RE_SET_ID_IN_URL.search(set_link.get("href", ""))
        if not set_match:
            continue
        set_id = set_match.group(1)
        if set_id in seen_sets or set_id == primary_set_id:
            continue
        seen_sets.add(set_id)
        block_row = block.find("div", class_=ROW_CLASS)
        fallback_cards = tuple(parse_cards(block_row or block, f"{SITE_BASE}/set/{set_id}"))
        additional.append(
            AdditionalSet(
                label=heading_text.removeprefix("Additional Set - ").strip(),
                set_id=set_id,
                url=f"{SITE_BASE}/set/{set_id}",
                cards=fallback_cards,
            )
        )

    return SetPage(
        title=title or "(untitled)",
        creator=creator,
        url=url,
        primary_cards=primary_cards,
        additional=tuple(additional),
    )


def ensure_page(html: str, url: str) -> None:
    if "Just a moment..." in html and "cf-chl" in html:
        raise TpdbError(
            f"TPDb returned a Cloudflare challenge for {url}. "
            "Try again later, or open the set in a browser and retry."
        )


def fetch_set_page(client: HttpClient, cache: Cache, set_id: str) -> SetPage:
    url = f"{SITE_BASE}/set/{set_id}"
    key = f"set:{set_id}"
    html = cache.get(key, SET_CACHE_TTL)
    if isinstance(html, str):
        ensure_page(html, url)
    else:
        response = client.get(url)
        html = response.text
        ensure_page(html, url)
        cache.set(key, html)
    return parse_set_page(html, url)


def collect_cards(
    client: HttpClient,
    cache: Cache,
    target: Target,
    *,
    include_additional: bool,
) -> tuple[SetPage, list[Card]]:
    page = fetch_set_page(client, cache, target.set_id)
    cards = list(page.primary_cards)

    if include_additional:
        seen_sets = {target.set_id}
        for extra in page.additional:
            if extra.set_id in seen_sets:
                continue
            seen_sets.add(extra.set_id)
            try:
                extra_page = fetch_set_page(client, cache, extra.set_id)
                extra_cards = list(extra_page.primary_cards)
            except (TpdbError, UserError) as exc:
                print(
                    f"[warning] could not read additional set {extra.url}: {exc}",
                    file=sys.stderr,
                )
                extra_cards = list(extra.cards)
            cards.extend(extra_cards)

    return page, cards


# ---------------------------------------------------------------------------
# Title and external ID resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TitleInfo:
    tmdb_id: str | None
    tmdb_type: str | None
    title: str
    year: int | None


@dataclass(frozen=True)
class ExternalIds:
    imdb_id: str | None
    tvdb_id: str | None
    source: str
    tmdb_id: str | None = None
    mediux_id: str | None = None


def titles_plausibly_match(left: str, right: str) -> bool:
    a = normalize_title(left)
    b = normalize_title(right)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    a_tokens = set(a.split())
    b_tokens = set(b.split())
    overlap = len(a_tokens & b_tokens) / max(len(a_tokens), len(b_tokens))
    return overlap >= 0.6


def lookup_tvmaze_tvdb(
    client: HttpClient,
    imdb_id: str,
    *,
    title: str,
    year: int | None,
    verify: bool,
) -> str | None:
    """Map an IMDb ID to a TVDb ID through TVMaze's public lookup."""
    response = client.get(
        f"{TVMAZE_BASE}/lookup/shows",
        params={"imdb": imdb_id},
        allow_statuses=(404,),
    )
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if verify:
        name = str(payload.get("name") or "")
        if not titles_plausibly_match(title, name):
            return None
        premiered = str(payload.get("premiered") or "")
        if year is not None and premiered[:4].isdigit():
            if abs(int(premiered[:4]) - year) > 1:
                return None
    externals = payload.get("externals") or {}
    tvdb_id = externals.get("thetvdb")
    return str(tvdb_id) if tvdb_id else None


def _mediux_ids(data: object) -> ExternalIds | None:
    """Build ExternalIds from a Mediux title response."""
    if not isinstance(data, dict):
        return None
    externals = data.get("externalIds")
    if not isinstance(externals, dict):
        return None
    result = ExternalIds(
        imdb_id=str(externals["imdb"]) if externals.get("imdb") else None,
        tvdb_id=str(externals["tvdb"]) if externals.get("tvdb") else None,
        source="mediux",
        tmdb_id=str(externals["tmdb"]) if externals.get("tmdb") else None,
        mediux_id=str(data["id"]) if data.get("id") else None,
    )
    return result if (result.imdb_id or result.tvdb_id or result.tmdb_id) else None


def lookup_mediux_ids(
    client: HttpClient,
    cache: Cache,
    *,
    kind: str,
    tmdb_id: str | None = None,
    imdb_id: str | None = None,
) -> ExternalIds | None:
    """Resolve a title's provider IDs through the Mediux public API.

    Mediux mirrors TMDB's IDs and exposes them in one JSON response, including
    the TVDb ID that Kometa needs for shows. It only lists titles that have
    published artwork, so a 404 means "not covered by Mediux", not "no such
    title", and the caller should keep its other fallbacks.

    Responses are revalidated with their ETag, so an unchanged title costs a
    304 rather than a full body.
    """
    family = "shows" if kind == "show" else "movies"
    lookups = [("tmdb", tmdb_id), ("imdb", imdb_id)]
    for provider, key in lookups:
        if not key:
            continue
        cache_key = f"mediux:v2:{family}:{provider}:{key}"
        entry = cache.get_payload(cache_key, EXTERNAL_CACHE_TTL)
        headers = {}
        if entry is not None and entry.get("etag"):
            headers["If-None-Match"] = str(entry["etag"])

        response = client.get(
            f"{MEDIUX_BASE}/{family}/{provider}/{quote(key)}",
            headers=headers,
            allow_statuses=(304, 400, 404, 410),
        )
        if response.status_code == 304:
            ids = _mediux_ids(entry.get("data") if entry is not None else None)
            if ids is not None:
                return ids
            continue
        if response.status_code != 200:
            continue
        try:
            payload = response.json()
        except ValueError:
            continue
        data = payload.get("data") if isinstance(payload, dict) else None
        ids = _mediux_ids(data)
        if ids is not None:
            cache.set(
                cache_key,
                {
                    "id": ids.mediux_id,
                    "externalIds": {
                        "imdb": ids.imdb_id,
                        "tvdb": ids.tvdb_id,
                        "tmdb": ids.tmdb_id,
                    },
                },
                etag=response.headers.get("ETag"),
            )
            return ids

    return None


def resolve_title(
    client: HttpClient,
    cache: Cache,
    card: Card,
) -> TitleInfo:
    key = f"title:{card.tpdb_title_id}"
    cached = cache.get(key, TITLE_CACHE_TTL)
    if isinstance(cached, dict):
        return TitleInfo(
            tmdb_id=cached.get("tmdb_id"),
            tmdb_type=cached.get("tmdb_type"),
            title=cached.get("title") or card.display_title,
            year=cached.get("year") or card.year,
        )

    response = client.get(card.page_url)
    ensure_page(response.text, card.page_url)
    soup = BeautifulSoup(response.text, "html.parser")
    meta = soup.select_one('div[data-media-source="tmdb"][data-media-id]')

    heading = soup.find("p", class_="h1")
    heading_text = heading.get_text(" ", strip=True) if heading is not None else ""
    base_title, _ = split_season(heading_text)
    year = parse_year(base_title)
    title = strip_year(base_title) or card.search_title

    info = TitleInfo(
        tmdb_id=str(meta.get("data-media-id")) if meta is not None else None,
        tmdb_type=str(meta.get("data-media-type")) if meta is not None else None,
        title=title or card.display_title,
        year=year or card.year,
    )
    cache.set(
        key,
        {
            "tmdb_id": info.tmdb_id,
            "tmdb_type": info.tmdb_type,
            "title": info.title,
            "year": info.year,
        },
    )
    return info


def normalize_title(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    value = value.casefold()
    value = re.sub(r"^(?:marvel'?s|the)\s+", "", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def imdb_candidate_score(
    item: dict,
    query_title: str,
    year: int | None,
    kind: str,
) -> float | None:
    allowed = SHOW_QIDS if kind == "show" else MOVIE_QIDS
    if item.get("qid") not in allowed:
        return None

    candidate = normalize_title(str(item.get("l") or ""))
    query = normalize_title(query_title)
    if not candidate or not query:
        return None

    if candidate == query:
        score = 100.0
    elif candidate in query or query in candidate:
        score = 80.0
    else:
        query_tokens = set(query.split())
        candidate_tokens = set(candidate.split())
        if not query_tokens or not candidate_tokens:
            return None
        overlap = len(query_tokens & candidate_tokens) / max(
            len(query_tokens), len(candidate_tokens)
        )
        score = 55.0 * overlap

    item_year = item.get("y")
    if year is not None and isinstance(item_year, int):
        if item_year == year:
            score += 15.0
        elif abs(item_year - year) <= 1:
            score += 5.0
        else:
            score -= 30.0
    elif year is not None and item_year is None:
        score -= 5.0

    return score


def search_imdb(
    client: HttpClient,
    title: str,
    year: int | None,
    kind: str,
) -> str | None:
    queries = [title]
    without_prefix = re.sub(r"^(?:Marvel'?s)\s+", "", title, flags=re.IGNORECASE)
    if without_prefix != title:
        queries.append(without_prefix)
    if year is not None:
        queries.extend(f"{query} {year}" for query in list(queries))

    candidates: dict[str, dict] = {}
    for query in dict.fromkeys(queries):
        url = f"{IMDB_SUGGEST}/{quote(query)}.json"
        response = client.get(url, allow_statuses=(404, 429))
        if response.status_code != 200:
            continue
        try:
            payload = response.json()
        except ValueError:
            continue
        for item in payload.get("d", []) if isinstance(payload, dict) else []:
            if isinstance(item, dict) and item.get("id"):
                candidates.setdefault(str(item["id"]), item)

    best_id = None
    best_score = 0.0
    for imdb_id, item in candidates.items():
        score = imdb_candidate_score(item, title, year, kind)
        if score is not None and score > best_score:
            best_id = imdb_id
            best_score = score

    return best_id if best_score >= 50.0 else None


def resolve_external_ids(
    client: HttpClient,
    cache: Cache,
    *,
    kind: str,
    tmdb_id: str | None,
    title: str,
    year: int | None,
) -> ExternalIds | None:
    # v2: Mediux fallback; the version keeps pre-change cached results from
    # hiding IDs it can now resolve.
    key = f"external:v2:{kind}:{tmdb_id or normalize_title(title)}:{year or ''}"
    cached = cache.get(key, EXTERNAL_CACHE_TTL)
    if isinstance(cached, dict):
        return ExternalIds(
            imdb_id=cached.get("imdb_id"),
            tvdb_id=cached.get("tvdb_id"),
            source=cached.get("source") or "cache",
            tmdb_id=cached.get("tmdb_id"),
            mediux_id=cached.get("mediux_id"),
        )

    imdb_id = None
    tvdb_id = None
    resolved_tmdb = tmdb_id
    resolved_mediux = None
    imdb_from_search = False
    source = "none"
    mediux: ExternalIds | None = None
    mediux_tmdb_checked = False

    if tmdb_id:
        tmdb_type = "tv" if kind == "show" else "movie"
        response = client.get(
            f"{TMDB_BASE}/{tmdb_type}/{tmdb_id}",
            allow_statuses=(403, 404),
        )
        if response.status_code == 200:
            page = response.text
            imdb_match = re.search(r"imdb\.com/title/(tt\d+)", page)
            tvdb_match = re.search(
                r"thetvdb\.com/(?:series|movies)/(\d+)", page
            ) or re.search(r"thetvdb\.com/\?tab=series&id=(\d+)", page)
            if imdb_match:
                imdb_id = imdb_match.group(1)
            if tvdb_match:
                tvdb_id = tvdb_match.group(1)
            if imdb_id or tvdb_id:
                source = "tmdb"

    # A TVDb ID is the gap that matters most for shows: ask Mediux with the
    # TMDb ID on the card before spending an IMDb title search.
    if kind == "show" and tmdb_id and not tvdb_id:
        mediux_tmdb_checked = True
        mediux = lookup_mediux_ids(client, cache, kind="show", tmdb_id=tmdb_id)
        if mediux is not None:
            imdb_id = imdb_id or mediux.imdb_id
            tvdb_id = mediux.tvdb_id
            resolved_tmdb = resolved_tmdb or mediux.tmdb_id
            resolved_mediux = resolved_mediux or mediux.mediux_id
            source = "mediux"

    if not imdb_id:
        imdb_id = search_imdb(client, title, year, kind)
        if imdb_id:
            imdb_from_search = True
            source = "imdb-search" if source == "none" else f"{source}+imdb-search"

    # Mediux fills the remaining gaps: a TVDb ID for a show, or a TMDb ID for
    # a movie that had none.
    if (kind == "show" and not tvdb_id) or (kind == "movie" and not resolved_tmdb):
        if mediux is None:
            mediux = lookup_mediux_ids(
                client,
                cache,
                kind=kind,
                tmdb_id=None if mediux_tmdb_checked else tmdb_id,
                imdb_id=imdb_id,
            )
        if mediux is not None:
            imdb_id = imdb_id or mediux.imdb_id
            tvdb_id = tvdb_id or mediux.tvdb_id
            resolved_tmdb = resolved_tmdb or mediux.tmdb_id
            resolved_mediux = resolved_mediux or mediux.mediux_id
            source = "mediux+imdb-search" if imdb_from_search else "mediux"

    if kind == "show" and imdb_id and not tvdb_id:
        tvdb_id = lookup_tvmaze_tvdb(
            client,
            imdb_id,
            title=title,
            year=year,
            verify=imdb_from_search,
        )
        if tvdb_id:
            source = "tvmaze+imdb-search" if imdb_from_search else "tvmaze"

    result = ExternalIds(
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
        source=source,
        tmdb_id=resolved_tmdb,
        mediux_id=resolved_mediux,
    )
    if result.imdb_id or result.tvdb_id or result.tmdb_id:
        cache.set(
            key,
            {
                "imdb_id": result.imdb_id,
                "tvdb_id": result.tvdb_id,
                "tmdb_id": result.tmdb_id,
                "mediux_id": result.mediux_id,
                "source": result.source,
            },
        )
    return result if (result.imdb_id or result.tvdb_id or result.tmdb_id) else None


# ---------------------------------------------------------------------------
# Entries and YAML
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    kind: str  # movie or show
    provider: str
    key: str
    label: str
    poster: str | None
    seasons: tuple[tuple[int, str], ...] = ()
    source_url: str = ""
    warnings: tuple[str, ...] = ()
    aliases: frozenset[str] = frozenset()


def suggested_filename(entry: Entry) -> str:
    return provider_filename(entry.label, entry.provider, entry.key)


def render_entry(entry: Entry) -> str:
    lines = [
        "# Posters from:",
        f"# {entry.source_url}",
    ]
    lines += [f"# WARNING: {comment(warning)}" for warning in entry.warnings]
    lines += ["", "metadata:", ""]
    lines.append(f"  {entry.key}: # {comment(entry.label)}")
    if entry.poster:
        lines.append(f"    url_poster: {quoted(entry.poster)}")
    if entry.seasons:
        lines.append("    seasons:")
        for number, url in entry.seasons:
            lines.append(f"      {number}:")
            lines.append(f"        url_poster: {quoted(url)}")
    return "\n".join(lines).rstrip() + "\n"


def build_entry(
    client: HttpClient,
    cache: Cache,
    cards: list[Card],
) -> Entry | None:
    first = cards[0]
    if first.kind == "collection":
        return None

    info = resolve_title(client, cache, first)
    warnings: list[str] = []

    if first.kind == "show":
        external = resolve_external_ids(
            client,
            cache,
            kind="show",
            tmdb_id=info.tmdb_id,
            title=info.title or first.search_title,
            year=info.year or first.year,
        )
        if external is None:
            print(
                f"[warning] no TVDb or IMDb ID found for {first.display_title}",
                file=sys.stderr,
            )
            return None
        if external.tvdb_id:
            provider, key = "tvdb", external.tvdb_id
        elif external.imdb_id:
            provider, key = "imdb", external.imdb_id
        else:
            print(
                f"[warning] no TVDb or IMDb ID found for {first.display_title}",
                file=sys.stderr,
            )
            return None
        if provider == "imdb" and "imdb-search" in external.source:
            warnings.append(
                "IMDb ID was resolved by title search; verify it matches this show."
            )

        aliases = provider_alias_keys(
            tmdb_id=info.tmdb_id or external.tmdb_id,
            tvdb_id=external.tvdb_id,
            imdb_id=external.imdb_id,
            mediux_id=external.mediux_id,
        )
        cover = next((card for card in cards if card.season is None), None)
        seasons: dict[int, str] = {}
        for card in cards:
            if card.season is not None and card.season not in seasons:
                seasons[card.season] = card.poster_url
        poster = cover.poster_url if cover is not None else None
        if not poster and not seasons:
            return None
        return Entry(
            kind="show",
            provider=provider,
            key=key,
            label=first.display_title,
            poster=poster,
            seasons=tuple(sorted(seasons.items())),
            source_url=first.source_url,
            warnings=tuple(warnings),
            aliases=aliases,
        )

    if first.kind == "movie":
        aliases: frozenset[str]
        if info.tmdb_id:
            provider, key = "tmdb", info.tmdb_id
            aliases = provider_alias_keys(tmdb_id=info.tmdb_id)
        else:
            external = resolve_external_ids(
                client,
                cache,
                kind="movie",
                tmdb_id=None,
                title=info.title or first.search_title,
                year=info.year or first.year,
            )
            if external is None or not (external.tmdb_id or external.imdb_id):
                print(
                    f"[warning] no TMDb or IMDb ID found for {first.display_title}",
                    file=sys.stderr,
                )
                return None
            if external.tmdb_id:
                provider, key = "tmdb", external.tmdb_id
            else:
                provider, key = "imdb", external.imdb_id
            aliases = provider_alias_keys(
                tmdb_id=external.tmdb_id,
                imdb_id=external.imdb_id,
                mediux_id=external.mediux_id,
            )
            if "imdb-search" in external.source:
                provider_name = "TMDb" if provider == "tmdb" else "IMDb"
                warnings.append(
                    f"{provider_name} ID was resolved by title search; "
                    "verify it matches this movie."
                )

        poster = next((card.poster_url for card in cards if card.poster_url), None)
        if not poster:
            return None
        return Entry(
            kind="movie",
            provider=provider,
            key=key,
            label=first.display_title,
            poster=poster,
            source_url=first.source_url,
            warnings=tuple(warnings),
            aliases=aliases,
        )

    return None


def build_entries(
    client: HttpClient,
    cache: Cache,
    cards: list[Card],
) -> tuple[list[Entry], list[Card], list[Card]]:
    groups: dict[str, list[Card]] = {}
    order: list[str] = []
    collection_cards: list[Card] = []
    for card in cards:
        if card.kind == "collection":
            collection_cards.append(card)
            continue
        if card.tpdb_title_id not in groups:
            groups[card.tpdb_title_id] = []
            order.append(card.tpdb_title_id)
        groups[card.tpdb_title_id].append(card)

    entries: list[Entry] = []
    skipped: list[Card] = []
    for title_id in order:
        group = groups[title_id]
        try:
            entry = build_entry(client, cache, group)
        except (TpdbError, UserError) as exc:
            print(f"[warning] {group[0].display_title}: {exc}", file=sys.stderr)
            skipped.append(group[0])
            continue
        if entry is None:
            skipped.append(group[0])
            continue
        entries.append(entry)

    entries.sort(key=lambda entry: entry.label.casefold())
    return entries, skipped, collection_cards


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def build_artifacts(entries: list[Entry], *, anime: bool) -> list[Artifact]:
    movie_folder = "anime-movies" if anime else "movies"
    show_folder = "anime" if anime else "shows"
    artifacts = []
    for entry in entries:
        folder = show_folder if entry.kind == "show" else movie_folder
        artifacts.append(
            Artifact(
                folder=folder,
                filename=suggested_filename(entry),
                content=render_entry(entry),
                aliases=entry.aliases,
            )
        )
    return artifacts


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Write Kometa metadata YAML for a ThePosterDB set into data/metadata/.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            """\
            Examples:
              %(prog)s https://theposterdb.com/set/11318
              %(prog)s 11318 --additional-content
              %(prog)s https://theposterdb.com/set/11318 --dry-run
              %(prog)s 11318 --additional-content --anime

            The primary poster grid is always read. --additional-content also
            reads every "Additional Set" linked from the page. Collection cards
            are skipped; only movie and show metadata files are written.
            """
        ),
    )
    parser.add_argument("urls", nargs="+", metavar="SET", help="TPDb set URL or set ID (repeatable)")
    parser.add_argument(
        "--additional-content",
        action="store_true",
        help='Also read the page\'s "Additional Set" links',
    )
    parser.add_argument(
        "--anime",
        action="store_true",
        help="Write to data/metadata/anime and anime-movies instead of shows and movies",
    )
    parser.add_argument(
        "--metadata-dir",
        type=Path,
        default=default_metadata_dir(),
        metavar="PATH",
        help="Metadata root to write into (default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the files that would be written without writing them",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        metavar="SECONDS",
        help=f"Delay between requests (default: {DEFAULT_DELAY})",
    )
    parser.add_argument("--no-cache", action="store_true", help="Do not read or write the response cache")
    parser.add_argument("-v", "--verbose", action="store_true", help="Log requests to stderr")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def process_target(
    client: HttpClient,
    cache: Cache,
    target: Target,
    *,
    include_additional: bool,
) -> tuple[SetPage, list[Entry], list[Card], list[Card]]:
    page, cards = collect_cards(
        client,
        cache,
        target,
        include_additional=include_additional,
    )
    entries, skipped, collections = build_entries(client, cache, cards)
    if not entries:
        raise NoArtworkError(
            f"TPDb set {target.set_id} has no movie or show artwork that this run would write.\n"
            "Collection cards are skipped; try --additional-content if the page links "
            "related sets."
        )
    return page, entries, skipped, collections


def describe(page: SetPage, entries: list[Entry]) -> None:
    info(f"TPDb set: {page.title}")
    if page.creator:
        info(f"  Creator: {page.creator}")
    info(f"  Source: {page.url}")
    info(
        f"  Posters: {len(page.primary_cards)} primary"
        + (f", {len(page.additional)} additional set(s)" if page.additional else "")
    )
    movie_count = sum(1 for entry in entries if entry.kind == "movie")
    show_count = sum(1 for entry in entries if entry.kind == "show")
    details = []
    if movie_count:
        details.append(f"{movie_count} movie file(s)")
    if show_count:
        details.append(f"{show_count} show file(s)")
    info(f"  Will write: {', '.join(details) if details else 'nothing'}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        targets = [parse_target(url) for url in args.urls]
    except UserError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1

    client = HttpClient(
        delay=args.delay,
        verbose=args.verbose,
    )
    cache = Cache(default_cache_dir(), enabled=not args.no_cache)
    if not args.no_cache:
        pruned = cache.prune()
        if pruned and args.verbose:
            print(f"[tpdb] pruned {pruned} stale cache file(s)", file=sys.stderr)
    used: set[tuple[str, str]] = set()
    failures = 0

    for index, target in enumerate(targets, start=1):
        if len(targets) > 1:
            info(f"[{index}/{len(targets)}] {target.url}")
        try:
            page, entries, skipped, collections = process_target(
                client,
                cache,
                target,
                include_additional=args.additional_content,
            )
        except (UserError, TpdbError) as exc:
            print(f"[error] {exc}", file=sys.stderr)
            failures += 1
            continue

        describe(page, entries)
        artifacts = build_artifacts(entries, anime=args.anime)
        write_metadata_artifacts(
            artifacts,
            metadata_dir=args.metadata_dir,
            dry_run=args.dry_run,
            used=used,
        )

        if collections:
            titles = ", ".join(card.display_title for card in collections[:5])
            more = " and more" if len(collections) > 5 else ""
            info(f"  Collection cards skipped: {titles}{more}")

        if skipped:
            titles = ", ".join(card.display_title for card in skipped[:5])
            more = " and more" if len(skipped) > 5 else ""
            info(f"  Skipped: {titles}{more}")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
