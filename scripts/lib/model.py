"""The source-independent content of one Kometa metadata file."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence


@dataclass(frozen=True)
class ArtOptions:
    """Which optional artwork a run writes. Posters are always included."""

    backdrops: bool = False
    logos: bool = False
    titlecards: bool = False


@dataclass(frozen=True)
class EpisodeArt:
    number: int
    titlecard: str


@dataclass(frozen=True)
class SeasonArt:
    number: int
    poster: str | None = None
    episodes: tuple[EpisodeArt, ...] = ()


class HasArtwork(Protocol):
    poster: str | None
    backdrop: str | None
    logo: str | None
    seasons: Sequence[SeasonArt]


def titlecard_count(item: HasArtwork) -> int:
    return sum(len(season.episodes) for season in item.seasons)


def has_artwork(item: HasArtwork, options: ArtOptions) -> bool:
    """Whether `item` would produce at least one asset in its YAML file."""
    return bool(
        item.poster
        or any(season.poster for season in item.seasons)
        or (options.backdrops and item.backdrop)
        or (options.logos and item.logo)
        or (options.titlecards and titlecard_count(item) > 0)
    )


@dataclass(frozen=True)
class TitleEntry:
    """One title, ready to render: the key Kometa matches on plus its artwork."""

    kind: str  # "movie" or "show"
    provider: str
    key: str
    label: str
    source_url: str
    poster: str | None = None
    backdrop: str | None = None
    logo: str | None = None
    seasons: tuple[SeasonArt, ...] = ()
    warnings: tuple[str, ...] = ()
    aliases: frozenset[str] = frozenset()
