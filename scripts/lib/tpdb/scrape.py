"""TPDb set pages: URL parsing, poster cards and "Additional Set" links."""

from __future__ import annotations

import re
from dataclasses import dataclass

try:
    from bs4 import BeautifulSoup, Tag
except ImportError:  # pragma: no cover - dependency error path
    import sys

    sys.exit(
        "Error: the 'beautifulsoup4' library is required. "
        "Install it with: pip install beautifulsoup4"
    )

from ..cli import Target, split_url
from ..console import warn
from ..errors import SourceError, UserError
from .client import SITE_BASE, TpdbClient

SET_HOSTS = {"theposterdb.com", "www.theposterdb.com"}
ROW_CLASS = ["row", "d-flex", "flex-wrap", "m-0", "w-100", "mx-n1", "mt-n1"]
ADDITIONAL_PREFIX = "Additional Set - "

RE_SET_ID_IN_URL = re.compile(r"/set/(\d+)")
RE_POSTER_ID_IN_URL = re.compile(r"/(?:poster|posters)/(\d+)")
RE_DIGITS = re.compile(r"\d+")
RE_YEAR_SUFFIX = re.compile(r"\s*\((\d{4})\)\s*$")
RE_SEASON_SUFFIX = re.compile(
    r"^(?P<base>.+?)\s+-\s+(?:Season\s+(?P<season>\d+)|(?P<specials>Specials))\s*$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Titles and URLs
# ---------------------------------------------------------------------------


def split_season(title: str) -> tuple[str, int | None]:
    """("Show (2020)", 2) from "Show (2020) - Season 2"; Specials are season 0."""
    match = RE_SEASON_SUFFIX.match(title)
    if not match:
        return title.strip(), None
    season = int(match.group("season")) if match.group("season") else 0
    return match.group("base").strip(), season


def parse_year(title: str) -> int | None:
    match = RE_YEAR_SUFFIX.search(title)
    return int(match.group(1)) if match else None


def strip_year(title: str) -> str:
    return RE_YEAR_SUFFIX.sub("", title).strip()


def parse_target(value: str) -> Target:
    """Accept a TPDb set URL or a bare set ID."""
    value = value.strip()
    if not value:
        raise UserError("Empty set URL.")
    if RE_DIGITS.fullmatch(value):
        return Target(value, f"{SITE_BASE}/set/{value}")

    host, path = split_url(value)

    if host in SET_HOSTS:
        match = RE_SET_ID_IN_URL.fullmatch(path)
        if match:
            return Target(match.group(1), f"{SITE_BASE}/set/{match.group(1)}")
        if RE_POSTER_ID_IN_URL.fullmatch(path):
            raise UserError(
                "That is a poster page, not a set page.\n"
                "Open the set from the poster and use its /set/XXXXX URL."
            )
        raise UserError(
            f"Not a TPDb set URL: {value}\nExpected https://theposterdb.com/set/XXXXX"
        )

    if "mediux.io" in host or "mediux.pro" in host:
        raise UserError("Mediux sets are handled by mediux_to_kometa.py.")

    raise UserError(
        f"Unsupported URL: {value}\nUse a TPDb set URL such as https://theposterdb.com/set/11318"
    )


# ---------------------------------------------------------------------------
# Page model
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


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _title_page_link(element: Tag, kind: str) -> Tag | None:
    """The card's link to the title page, preferring the one titled like the card's kind."""
    fallback = None
    for link in element.select('a[href*="/posters/"]'):
        if not RE_POSTER_ID_IN_URL.search(link.get("href", "")):
            continue
        if (link.get("title") or "").lower() == kind:
            return link
        fallback = fallback or link
    return fallback


def parse_cards(container: Tag, source_url: str) -> list[Card]:
    cards: list[Card] = []
    for element in container.select("div.overlay.rounded-poster"):
        poster_id = element.get("data-poster-id")
        kind = (element.get("data-poster-type") or "").lower()
        title_element = element.select_one("p.p-0.mb-1.text-break")
        title = title_element.get_text(" ", strip=True) if title_element else ""
        if not poster_id or not title:
            continue

        link = _title_page_link(element, kind)
        page_match = RE_POSTER_ID_IN_URL.search(link.get("href", "")) if link else None
        if not page_match:
            continue

        if kind == "season":
            kind = "show"
        base_title, season = split_season(title)
        cards.append(
            Card(
                poster_id=str(poster_id),
                kind=kind,
                title=title,
                display_title=base_title,
                search_title=strip_year(base_title),
                year=parse_year(base_title),
                season=season,
                page_url=f"{SITE_BASE}/posters/{page_match.group(1)}",
                tpdb_title_id=page_match.group(1),
                poster_url=f"{SITE_BASE}/api/assets/{poster_id}",
                source_url=source_url,
            )
        )
    return cards


def _set_id(link: Tag) -> str:
    return RE_SET_ID_IN_URL.search(link.get("href", "")).group(1)


def _pick_set_link(links: list[Tag], primary_set_id: str | None) -> Tag:
    """The link that names an additional set: "View All", else the last non-primary link."""
    for link in links:
        if "view all" in link.get_text(" ", strip=True).casefold():
            return link
    others = [link for link in links if _set_id(link) != primary_set_id]
    return (others or links)[-1]


def _parse_header(soup: BeautifulSoup) -> tuple[str, str | None]:
    element = soup.find(id="set-title")
    if element is None:
        return "", None
    title_link = element.find("a", href=re.compile(r"/posters/"))
    if title_link is not None:
        title = title_link.get_text(" ", strip=True)
    else:
        title = element.get_text(" ", strip=True).split(" by ", 1)[0]
    user_link = element.find("a", href=re.compile(r"/user/"))
    creator = user_link.get_text(" ", strip=True) if user_link is not None else None
    return title, creator


def _parse_additional(soup: BeautifulSoup, primary_set_id: str | None) -> list[AdditionalSet]:
    additional: list[AdditionalSet] = []
    seen: set[str] = set()
    for block in soup.find_all("div", class_="mt-4"):
        heading = block.find("p", class_="h2")
        if heading is None:
            continue
        heading_text = heading.get_text(" ", strip=True)
        if not heading_text.startswith(ADDITIONAL_PREFIX):
            continue
        links = block.find_all("a", href=RE_SET_ID_IN_URL)
        if not links:
            continue

        set_id = _set_id(_pick_set_link(links, primary_set_id))
        if set_id in seen or set_id == primary_set_id:
            continue
        seen.add(set_id)
        url = f"{SITE_BASE}/set/{set_id}"
        cards = parse_cards(block.find("div", class_=ROW_CLASS) or block, url)
        additional.append(
            AdditionalSet(
                label=heading_text.removeprefix(ADDITIONAL_PREFIX).strip(),
                set_id=set_id,
                url=url,
                cards=tuple(cards),
            )
        )
    return additional


def parse_set_page(html: str, url: str) -> SetPage:
    soup = BeautifulSoup(html, "html.parser")
    title, creator = _parse_header(soup)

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

    match = RE_SET_ID_IN_URL.search(url)
    primary_set_id = match.group(1) if match else None
    return SetPage(
        title=title or "(untitled)",
        creator=creator,
        url=url,
        primary_cards=tuple(parse_cards(primary_rows[0], url)),
        additional=tuple(_parse_additional(soup, primary_set_id)),
    )


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def fetch_set_page(client: TpdbClient, set_id: str) -> SetPage:
    url = f"{SITE_BASE}/set/{set_id}"
    key = f"set:{set_id}"
    html = client.cache.get(key)
    if not isinstance(html, str):
        html = client.fetch_page(url)
        client.cache.set(key, html)
    return parse_set_page(html, url)


def collect_cards(
    client: TpdbClient, target: Target, *, include_additional: bool
) -> tuple[SetPage, list[Card]]:
    """The set's primary cards, plus those of its additional sets when asked."""
    page = fetch_set_page(client, target.set_id)
    cards = list(page.primary_cards)
    if not include_additional:
        return page, cards

    seen = {target.set_id}
    for extra in page.additional:
        if extra.set_id in seen:
            continue
        seen.add(extra.set_id)
        try:
            cards.extend(fetch_set_page(client, extra.set_id).primary_cards)
        except (SourceError, UserError) as exc:
            warn(f"could not read additional set {extra.url}: {exc}")
            cards.extend(extra.cards)
    return page, cards
