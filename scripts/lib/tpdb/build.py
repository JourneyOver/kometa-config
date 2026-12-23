"""Turn TPDb poster cards into TitleEntry objects."""

from __future__ import annotations

from dataclasses import dataclass

from ..cli import Target
from ..console import info, warn
from ..errors import NoArtworkError, SourceError, UserError
from ..ids import PROVIDER_LABELS, ProviderIds
from ..model import SeasonArt, TitleEntry
from .client import TpdbClient
from .resolve import IdResolver, TitleInfo, resolve_title
from .scrape import Card, SetPage, collect_cards


@dataclass(frozen=True)
class BuildResult:
    entries: list[TitleEntry]
    skipped: list[Card]  # first card of each title that could not be written
    collections: list[Card]  # collection cards, never written


def _show_entry(resolver: IdResolver, cards: list[Card], title: TitleInfo) -> TitleEntry | None:
    first = cards[0]
    resolved = resolver.resolve(
        kind="show",
        tmdb_id=title.tmdb_id,
        title=title.title or first.search_title,
        year=title.year or first.year,
    )
    chosen = resolved.ids.preferred("show", providers=("tvdb", "imdb")) if resolved else None
    if chosen is None:
        warn(f"no TVDb or IMDb ID found for {first.display_title}")
        return None
    provider, key = chosen

    warnings = []
    if provider == "imdb" and resolved.imdb_from_search:
        warnings.append("IMDb ID was resolved by title search; verify it matches this show.")

    cover = next((card for card in cards if card.season is None), None)
    seasons: dict[int, str] = {}
    for card in cards:
        if card.season is not None:
            seasons.setdefault(card.season, card.poster_url)
    poster = cover.poster_url if cover is not None else None
    if not poster and not seasons:
        return None

    return TitleEntry(
        kind="show",
        provider=provider,
        key=key,
        label=first.display_title,
        source_url=first.source_url,
        poster=poster,
        seasons=tuple(SeasonArt(number, url) for number, url in sorted(seasons.items())),
        warnings=tuple(warnings),
        aliases=resolved.ids.alias_keys("show"),
    )


def _movie_entry(resolver: IdResolver, cards: list[Card], title: TitleInfo) -> TitleEntry | None:
    first = cards[0]
    warnings = []
    if title.tmdb_id:
        ids = ProviderIds(tmdb=title.tmdb_id)
        provider, key = "tmdb", title.tmdb_id
    else:
        resolved = resolver.resolve(
            kind="movie",
            tmdb_id=None,
            title=title.title or first.search_title,
            year=title.year or first.year,
        )
        chosen = resolved.ids.preferred("movie") if resolved else None
        if chosen is None:
            warn(f"no TMDb or IMDb ID found for {first.display_title}")
            return None
        ids = resolved.ids
        provider, key = chosen
        if resolved.imdb_from_search:
            warnings.append(
                f"{PROVIDER_LABELS[provider]} ID was resolved by title search; "
                "verify it matches this movie."
            )

    poster = next((card.poster_url for card in cards if card.poster_url), None)
    if not poster:
        return None
    return TitleEntry(
        kind="movie",
        provider=provider,
        key=key,
        label=first.display_title,
        source_url=first.source_url,
        poster=poster,
        warnings=tuple(warnings),
        aliases=ids.alias_keys("movie"),
    )


def build_entry(client: TpdbClient, resolver: IdResolver, cards: list[Card]) -> TitleEntry | None:
    """One title's entry from all of its cards (cover plus season posters)."""
    first = cards[0]
    if first.kind not in {"show", "movie"}:
        return None
    title = resolve_title(client, first)
    build = _show_entry if first.kind == "show" else _movie_entry
    return build(resolver, cards, title)


def build_entries(client: TpdbClient, cards: list[Card]) -> BuildResult:
    resolver = IdResolver(client)
    groups: dict[str, list[Card]] = {}
    collections: list[Card] = []
    for card in cards:
        if card.kind == "collection":
            collections.append(card)
        else:
            groups.setdefault(card.tpdb_title_id, []).append(card)

    entries: list[TitleEntry] = []
    skipped: list[Card] = []
    for group in groups.values():
        try:
            entry = build_entry(client, resolver, group)
        except (SourceError, UserError) as exc:
            warn(f"{group[0].display_title}: {exc}")
            entry = None
        if entry is None:
            skipped.append(group[0])
        else:
            entries.append(entry)

    entries.sort(key=lambda entry: entry.label.casefold())
    return BuildResult(entries, skipped, collections)


def _names(cards: list[Card], limit: int = 5) -> str:
    names = ", ".join(card.display_title for card in cards[:limit])
    return names + (" and more" if len(cards) > limit else "")


def process_set(
    client: TpdbClient, target: Target, *, include_additional: bool
) -> tuple[SetPage, BuildResult]:
    page, cards = collect_cards(client, target, include_additional=include_additional)
    result = build_entries(client, cards)
    if not result.entries:
        raise NoArtworkError(
            f"TPDb set {target.set_id} has no movie or show artwork that this run would write.\n"
            "Collection cards are skipped; try --additional-content if the page links "
            "related sets."
        )
    return page, result


def describe(page: SetPage, result: BuildResult) -> None:
    info(f"TPDb set: {page.title}")
    if page.creator:
        info(f"  Creator: {page.creator}")
    info(f"  Source: {page.url}")
    info(
        f"  Posters: {len(page.primary_cards)} primary"
        + (f", {len(page.additional)} additional set(s)" if page.additional else "")
    )
    movies = sum(1 for entry in result.entries if entry.kind == "movie")
    shows = sum(1 for entry in result.entries if entry.kind == "show")
    details = [f"{n} {label} file(s)" for n, label in ((movies, "movie"), (shows, "show")) if n]
    info(f"  Will write: {', '.join(details) if details else 'nothing'}")
    if result.collections:
        info(f"  Collection cards skipped: {_names(result.collections)}")
    if result.skipped:
        info(f"  Skipped: {_names(result.skipped)}")
