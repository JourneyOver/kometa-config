"""Mediux API payloads -> typed titles. Pure parsing; no network."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..errors import UserError
from ..ids import ProviderIds
from ..model import EpisodeArt, SeasonArt, titlecard_count

IMG_BASE = "https://img.mediux.io"
SITE_BASE = "https://mediux.io"

# Set routes this script understands, and the order they are probed in.
SUPPORTED_SET_KINDS: tuple[tuple[str, str], ...] = (
    ("show", "show-set"),
    ("movie", "movie-set"),
    ("collection", "collection-set"),
)

# Valid Mediux sets with no Kometa equivalent; probed only for an accurate error.
OTHER_SET_KINDS: tuple[tuple[str, str], ...] = (
    ("game", "game-set"),
    ("music", "music-set"),
    ("book", "book-set"),
    ("talent", "talent-set"),
    ("category", "category-set"),
)

# kind -> (API family, display name, date field used when `year` is absent)
KIND_SPECS = {
    "show": ("shows", "Show", "firstAirDate"),
    "movie": ("movies", "Movie", "releaseDate"),
    "collection": ("collections", "Collection", "firstReleaseDate"),
}


@dataclass(frozen=True)
class SetRef:
    kind: str
    data: dict


@dataclass(frozen=True)
class MediuxTitle:
    """A show, movie or collection as Mediux describes it, before it becomes an entry."""

    kind: str
    mediux_id: int
    title: str
    year: int | None
    poster: str | None
    backdrop: str | None
    logo: str | None
    seasons: tuple[SeasonArt, ...] = ()
    members: tuple[MediuxTitle, ...] = ()
    ids: ProviderIds = field(default_factory=ProviderIds)
    ids_missing: bool = False

    @property
    def label(self) -> str:
        if self.kind == "collection" or not self.year:
            return self.title
        return f"{self.title} ({self.year})"

    @property
    def titlecards(self) -> int:
        return titlecard_count(self)


def asset_url(raw: object) -> str | None:
    """Full-size URL for an API image object, or None when absent.

    Kometa downloads the file and hands a full-size poster to Plex, so this is
    the original rather than a resized AVIF.
    """
    if not isinstance(raw, dict):
        return None
    image_id, extension = raw.get("id"), raw.get("extension")
    if not image_id or not extension:
        return None
    return f"{IMG_BASE}/assets/original/{image_id}.{str(extension).lower()}"


def _as_id(value: object) -> str | None:
    return None if value is None or value == "" else str(value)


def _numbered(raw_items: object, number_key: str) -> dict[int, dict]:
    """Dicts from an API list keyed by their integer number (last one wins)."""
    items: dict[int, dict] = {}
    if isinstance(raw_items, list):
        for raw in raw_items:
            if isinstance(raw, dict) and isinstance(raw.get(number_key), int):
                items[raw[number_key]] = raw
    return items


def parse_episodes(raw_episodes: object) -> tuple[EpisodeArt, ...]:
    """Episodes that have a titlecard, in episode order."""
    episodes = []
    for number, raw in sorted(_numbered(raw_episodes, "episodeNumber").items()):
        titlecard = asset_url(raw.get("titlecard"))
        if titlecard:
            episodes.append(EpisodeArt(number, titlecard))
    return tuple(episodes)


def parse_seasons(raw_seasons: object) -> tuple[SeasonArt, ...]:
    return tuple(
        SeasonArt(
            number=number,
            poster=asset_url(raw.get("poster")),
            episodes=parse_episodes(raw.get("episodes")),
        )
        for number, raw in sorted(_numbered(raw_seasons, "seasonNumber").items())
    )


def year_of(raw: dict, date_field: str) -> int | None:
    year = raw.get("year")
    if isinstance(year, int):
        return year
    date = raw.get(date_field)
    if isinstance(date, str) and len(date) >= 4 and date[:4].isdigit():
        return int(date[:4])
    return None


def title_from_raw(kind: str, raw: dict, *, members: tuple[MediuxTitle, ...] = ()) -> MediuxTitle:
    _family, name, date_field = KIND_SPECS[kind]
    return MediuxTitle(
        kind=kind,
        mediux_id=int(raw["id"]),
        title=str(raw.get("title") or f"{name} {raw['id']}"),
        year=year_of(raw, date_field),
        poster=asset_url(raw.get("poster")),
        backdrop=asset_url(raw.get("backdrop")),
        logo=asset_url(raw.get("logo")),
        seasons=parse_seasons(raw.get("seasons")) if kind == "show" else (),
        members=members,
    )


def title_from_set(ref: SetRef) -> MediuxTitle:
    """The title a set describes, before provider IDs are read."""
    if ref.kind not in KIND_SPECS:
        raise UserError(f"Unsupported set kind: {ref.kind}")  # pragma: no cover
    raw = ref.data.get(ref.kind)
    if not isinstance(raw, dict) or "id" not in raw:
        raise UserError(f"The set does not include a {ref.kind}.")
    members: tuple[MediuxTitle, ...] = ()
    if ref.kind == "collection":
        members = tuple(
            title_from_raw("movie", member)
            for member in raw.get("movies") or []
            if isinstance(member, dict) and "id" in member
        )
    return title_from_raw(ref.kind, raw, members=members)


def parse_external_ids(data: object) -> ProviderIds:
    """Provider IDs from a Mediux title response (empty if it has none)."""
    external = data.get("externalIds") if isinstance(data, dict) else None
    if not isinstance(external, dict):
        return ProviderIds()
    return ProviderIds(
        tmdb=_as_id(external.get("tmdb")),
        tvdb=_as_id(external.get("tvdb")),
        imdb=_as_id(external.get("imdb")),
        mediux=_as_id(data.get("id")),
    )
