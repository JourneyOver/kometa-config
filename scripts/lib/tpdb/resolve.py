"""Resolve a TPDb card to the provider IDs Kometa matches on.

TPDb title pages carry a TMDb ID. Everything else is filled in from, in order:
the TMDb page itself, the Mediux API, an IMDb title search, and TVMaze. IDs that
came from a title search are flagged so the file can ask the user to verify them.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from urllib.parse import quote

from bs4 import BeautifulSoup

from ..errors import SourceError
from ..ids import ProviderIds
from .client import IMDB_SUGGEST, TMDB_BASE, TVMAZE_BASE, TpdbClient
from .scrape import Card, parse_year, split_season, strip_year

SHOW_QIDS = {"tvSeries", "tvMiniSeries", "tvSpecial", "tvMovie", "tvShort"}
MOVIE_QIDS = {"movie", "tvMovie", "short", "video"}

RE_TMDB_IMDB = re.compile(r"imdb\.com/title/(tt\d+)")
RE_TMDB_TVDB = (
    re.compile(r"thetvdb\.com/(?:series|movies)/(\d+)"),
    re.compile(r"thetvdb\.com/\?tab=series&id=(\d+)"),
)


# ---------------------------------------------------------------------------
# Title matching
# ---------------------------------------------------------------------------


def normalize_title(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    value = re.sub(r"^(?:marvel'?s|the)\s+", "", value.casefold())
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def _token_overlap(a: str, b: str) -> float:
    a_tokens, b_tokens = set(a.split()), set(b.split())
    if not a_tokens or not b_tokens:
        return 0.0
    return len(a_tokens & b_tokens) / max(len(a_tokens), len(b_tokens))


def titles_plausibly_match(left: str, right: str) -> bool:
    a, b = normalize_title(left), normalize_title(right)
    if not a or not b:
        return False
    return a == b or a in b or b in a or _token_overlap(a, b) >= 0.6


def imdb_candidate_score(item: dict, query_title: str, year: int | None, kind: str) -> float | None:
    if item.get("qid") not in (SHOW_QIDS if kind == "show" else MOVIE_QIDS):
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
        overlap = _token_overlap(query, candidate)
        if not overlap:
            return None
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


# ---------------------------------------------------------------------------
# Title page
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TitleInfo:
    tmdb_id: str | None
    tmdb_type: str | None
    title: str
    year: int | None


def resolve_title(client: TpdbClient, card: Card) -> TitleInfo:
    """Read a card's TPDb title page for its TMDb ID, title and year."""
    key = f"title:{card.tpdb_title_id}"
    cached = client.cache.get(key)
    if isinstance(cached, dict):
        return TitleInfo(
            tmdb_id=cached.get("tmdb_id"),
            tmdb_type=cached.get("tmdb_type"),
            title=cached.get("title") or card.display_title,
            year=cached.get("year") or card.year,
        )

    soup = BeautifulSoup(client.fetch_page(card.page_url), "html.parser")
    meta = soup.select_one('div[data-media-source="tmdb"][data-media-id]')
    heading = soup.find("p", class_="h1")
    base_title, _season = split_season(heading.get_text(" ", strip=True) if heading else "")

    title_info = TitleInfo(
        tmdb_id=str(meta.get("data-media-id")) if meta is not None else None,
        tmdb_type=str(meta.get("data-media-type")) if meta is not None else None,
        title=strip_year(base_title) or card.search_title or card.display_title,
        year=parse_year(base_title) or card.year,
    )
    client.cache.set(
        key,
        {
            "tmdb_id": title_info.tmdb_id,
            "tmdb_type": title_info.tmdb_type,
            "title": title_info.title,
            "year": title_info.year,
        },
    )
    return title_info


# ---------------------------------------------------------------------------
# ID lookups
# ---------------------------------------------------------------------------


def _json_or_none(response) -> object | None:
    try:
        return response.json()
    except ValueError:
        return None


def ids_from_tmdb_page(client: TpdbClient, kind: str, tmdb_id: str) -> ProviderIds:
    """IMDb and TVDb IDs linked from the title's TMDb page."""
    tmdb_type = "tv" if kind == "show" else "movie"
    response = client.http.get(f"{TMDB_BASE}/{tmdb_type}/{tmdb_id}", allow_statuses=(403, 404))
    if response.status_code != 200:
        return ProviderIds()
    page = response.text
    imdb = RE_TMDB_IMDB.search(page)
    tvdb = next((m for pattern in RE_TMDB_TVDB if (m := pattern.search(page))), None)
    return ProviderIds(
        imdb=imdb.group(1) if imdb else None,
        tvdb=tvdb.group(1) if tvdb else None,
    )


def search_imdb(client: TpdbClient, title: str, year: int | None, kind: str) -> str | None:
    """The best-scoring IMDb ID for a title from IMDb's suggestion API, if convincing."""
    queries = [title]
    without_prefix = re.sub(r"^(?:Marvel'?s)\s+", "", title, flags=re.IGNORECASE)
    if without_prefix != title:
        queries.append(without_prefix)
    if year is not None:
        queries.extend(f"{query} {year}" for query in list(queries))

    candidates: dict[str, dict] = {}
    for query in dict.fromkeys(queries):
        response = client.http.get(f"{IMDB_SUGGEST}/{quote(query)}.json", allow_statuses=(404, 429))
        if response.status_code != 200:
            continue
        payload = _json_or_none(response)
        for item in payload.get("d", []) if isinstance(payload, dict) else []:
            if isinstance(item, dict) and item.get("id"):
                candidates.setdefault(str(item["id"]), item)

    best_id, best_score = None, 0.0
    for imdb_id, item in candidates.items():
        score = imdb_candidate_score(item, title, year, kind)
        if score is not None and score > best_score:
            best_id, best_score = imdb_id, score
    return best_id if best_score >= 50.0 else None


def lookup_tvmaze_tvdb(
    client: TpdbClient, imdb_id: str, *, title: str, year: int | None, verify: bool
) -> str | None:
    """Map an IMDb ID to a TVDb ID through TVMaze's public lookup."""
    response = client.http.get(
        f"{TVMAZE_BASE}/lookup/shows", params={"imdb": imdb_id}, allow_statuses=(404,)
    )
    if response.status_code != 200:
        return None
    payload = _json_or_none(response)
    if not isinstance(payload, dict):
        return None
    if verify:
        if not titles_plausibly_match(title, str(payload.get("name") or "")):
            return None
        premiered = str(payload.get("premiered") or "")
        if year is not None and premiered[:4].isdigit() and abs(int(premiered[:4]) - year) > 1:
            return None
    tvdb_id = (payload.get("externals") or {}).get("thetvdb")
    return str(tvdb_id) if tvdb_id else None


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedIds:
    ids: ProviderIds
    imdb_from_search: bool = False  # the IMDb ID is a title-search guess


class IdResolver:
    """Fill in the provider IDs Kometa needs for one title."""

    def __init__(self, client: TpdbClient) -> None:
        self.client = client

    def resolve(
        self, *, kind: str, tmdb_id: str | None, title: str, year: int | None
    ) -> ResolvedIds | None:
        # v3: the cached shape changed; the version keeps old entries from being read.
        key = f"external:v3:{kind}:{tmdb_id or normalize_title(title)}:{year or ''}"
        cached = self.client.cache.get(key)
        if isinstance(cached, dict):
            return ResolvedIds(
                ProviderIds(
                    tmdb=cached.get("tmdb"),
                    tvdb=cached.get("tvdb"),
                    imdb=cached.get("imdb"),
                    mediux=cached.get("mediux"),
                ),
                imdb_from_search=bool(cached.get("imdb_from_search")),
            )

        resolved = self._resolve(kind, tmdb_id, title, year)
        if not resolved.ids.has_any:
            return None
        ids = resolved.ids
        self.client.cache.set(
            key,
            {
                "tmdb": ids.tmdb,
                "tvdb": ids.tvdb,
                "imdb": ids.imdb,
                "mediux": ids.mediux,
                "imdb_from_search": resolved.imdb_from_search,
            },
        )
        return resolved

    def _resolve(self, kind: str, tmdb_id: str | None, title: str, year: int | None) -> ResolvedIds:
        client = self.client
        ids = ProviderIds(tmdb=tmdb_id)
        imdb_from_search = False

        if tmdb_id:
            ids = ids.merged(ids_from_tmdb_page(client, kind, tmdb_id))

        # A TVDb ID is the gap that matters most for shows: ask Mediux with the
        # TMDb ID on the card before spending an IMDb title search.
        mediux_hit: ProviderIds | None = None
        asked_mediux_by_tmdb = False
        if kind == "show" and tmdb_id and not ids.tvdb:
            asked_mediux_by_tmdb = True
            mediux_hit = client.mediux.find_ids("show", tmdb_id=tmdb_id)
            if mediux_hit:
                ids = ids.merged(mediux_hit)

        if not ids.imdb:
            found = search_imdb(client, title, year, kind)
            if found:
                ids = replace(ids, imdb=found)
                imdb_from_search = True

        # Mediux fills the remaining gaps: a TVDb ID for a show, or a TMDb ID
        # for a movie that had none.
        still_missing = (kind == "show" and not ids.tvdb) or (kind == "movie" and not ids.tmdb)
        if still_missing and mediux_hit is None:
            mediux_hit = client.mediux.find_ids(
                kind,
                tmdb_id=None if asked_mediux_by_tmdb else tmdb_id,
                imdb_id=ids.imdb,
            )
            if mediux_hit:
                ids = ids.merged(mediux_hit)

        if kind == "show" and ids.imdb and not ids.tvdb:
            tvdb = lookup_tvmaze_tvdb(
                client, ids.imdb, title=title, year=year, verify=imdb_from_search
            )
            if tvdb:
                ids = replace(ids, tvdb=tvdb)

        return ResolvedIds(ids, imdb_from_search)
