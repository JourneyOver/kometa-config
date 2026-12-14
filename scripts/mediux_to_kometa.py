#!/usr/bin/env python3
"""
mediux_to_kometa.py

Turn a Mediux Set into Kometa metadata YAML files inside a Kometa config.

The set is read from the Mediux public API (https://api.mediux.io), so no page
scraping, account, API key or token is involved. Artwork URLs are built from the
image IDs the API returns, at full size on https://img.mediux.io.

Files are written to the config's metadata folders; progress and reminders go to
stderr. Pass --dry-run to see what would be written without touching disk.

Usage:
    python scripts/mediux_to_kometa.py https://mediux.io/sets/13032
    python scripts/mediux_to_kometa.py https://mediux.pro/sets/13032
    python scripts/mediux_to_kometa.py 13032 --backdrops --logos
    python scripts/mediux_to_kometa.py 45123 --titlecards
    python scripts/mediux_to_kometa.py https://mediux.io/sets/45123 13032 --anime

What is generated:
    Shows        one metadata file in data/metadata/shows, keyed by the show's
                 TVDb ID (or its IMDb ID when Mediux has no TVDb ID), with season
                 posters and, with --titlecards, episode titlecards.
    Movies       one metadata file in data/metadata/movies, keyed by the movie's
                 TMDb ID.
    Collections  no collection file. Every member movie with artwork gets its
                 own metadata file in data/metadata/movies, so a collection set
                 is never grouped into a single "Movies" file.

Pass --anime to send shows to data/metadata/anime and movies (including the
member movies of a collection) to data/metadata/anime-movies instead.

Files are named "<Title> (<Year>) {<provider>-<id>}.yml", where the provider is
the one whose ID Kometa matches on: tmdb for movies, tvdb for shows (imdb when
TVDb is absent). When no provider ID is available the Mediux ID is used with the
provider "mediux". For example a set with two Godzilla movies writes
"Godzilla Minus One (2023) {tmdb-940721}.yml" and
"Godzilla Minus Zero (2026) {tmdb-1381071}.yml".

Posters are always included. Backdrops (`url_background`), logos (`url_logo`) and
episode titlecards are added with --backdrops, --logos and --titlecards.

Each file starts with the same source comment the rest of the repo uses:
    # Posters from:
    # https://mediux.io/sets/XXXXX

Metadata files belong in data/metadata/ (movies/, shows/, anime/ and
anime-movies/). Collection files in data/collections/ are never written by this
script.

Responses are cached and revalidated with ETags under the user cache directory,
and 429/503 answers from Mediux are honoured via Retry-After.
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
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse

try:
    import requests
except ImportError:  # pragma: no cover - dependency error path
    sys.exit("Error: the 'requests' library is required. Install it with: pip install requests")

__version__ = "2.3.0"

API_BASE = "https://api.mediux.io"
IMG_BASE = "https://img.mediux.io"
SITE_BASE = "https://mediux.io"

USER_AGENT = f"kometa-mediux-to-yaml/{__version__}"

REQUEST_TIMEOUT = 30
MAX_RETRY_WAIT = 60
MAX_ATTEMPTS = 3

# Set routes this script understands, and the order they are probed in.
SUPPORTED_SET_KINDS: tuple[tuple[str, str], ...] = (
    ("show", "show-set"),
    ("movie", "movie-set"),
    ("collection", "collection-set"),
)

# Set routes that are valid Mediux sets but have no Kometa equivalent. They are
# only probed to produce an accurate error message.
OTHER_SET_KINDS: tuple[tuple[str, str], ...] = (
    ("game", "game-set"),
    ("music", "music-set"),
    ("book", "book-set"),
    ("talent", "talent-set"),
    ("category", "category-set"),
)

RESERVED_FILENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{n}" for n in range(1, 10)),
    *(f"LPT{n}" for n in range(1, 10)),
}

RE_SET_ID_IN_URL = re.compile(r"/sets/(\d+)")
RE_DIGITS = re.compile(r"\d+")
RE_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class UserError(RuntimeError):
    """A problem the user can fix (bad URL, unsupported set, no usable artwork)."""


class MediuxError(RuntimeError):
    """A failed Mediux API request."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.request_id = request_id

    @property
    def is_missing(self) -> bool:
        return self.code in {"resource.notFound", "resource.gone"} or self.status in {404, 410}


class NoArtworkError(UserError):
    """The set exists but holds no artwork this run would print."""


# ---------------------------------------------------------------------------
# HTTP client with ETag cache and rate-limit handling
# ---------------------------------------------------------------------------


def default_cache_dir() -> Path:
    override = os.environ.get("MEDIUX_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / "mediux-api-cache"
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "mediux-api-cache"
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".cache") / "mediux-api-cache"


class MediuxClient:
    """Minimal read-only client for the Mediux public API."""

    def __init__(
        self,
        *,
        use_cache: bool = True,
        timeout: int = REQUEST_TIMEOUT,
        max_wait: int = MAX_RETRY_WAIT,
        verbose: bool = False,
        cache_dir: Path | None = None,
    ) -> None:
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", "User-Agent": USER_AGENT})
        self.use_cache = use_cache
        self.cache_dir = cache_dir or default_cache_dir()
        self.timeout = timeout
        self.max_wait = max_wait
        self.verbose = verbose

    def _log(self, message: str) -> None:
        if self.verbose:
            print(f"[mediux] {message}", file=sys.stderr)

    def _cache_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
        return self.cache_dir / f"{digest}.json"

    def _read_cache(self, url: str) -> dict | None:
        if not self.use_cache:
            return None
        path = self._cache_path(url)
        try:
            payload = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        if payload.get("version") != 1 or payload.get("url") != url or "data" not in payload:
            return None
        return payload

    def _write_cache(self, url: str, etag: str, data: object) -> None:
        if not self.use_cache:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            body = json.dumps(
                {
                    "version": 1,
                    "url": url,
                    "etag": etag,
                    "fetchedAt": datetime.now(timezone.utc).isoformat(),
                    "data": data,
                },
                ensure_ascii=False,
            )
            path = self._cache_path(url)
            temp = path.with_suffix(".tmp")
            temp.write_text(body, "utf-8")
            os.replace(temp, path)
        except OSError as exc:
            self._log(f"could not write cache: {exc}")

    @staticmethod
    def _retry_delay(response: requests.Response) -> int | None:
        value = response.headers.get("Retry-After")
        if not value:
            return None
        value = value.strip()
        if value.isdigit():
            return int(value)
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0, int((when - datetime.now(timezone.utc)).total_seconds()))

    def cached(self, path: str) -> object | None:
        """Return a cached response body without revalidating it.

        Only for resources whose data cannot change for a given ID, such as an
        Asset's extension. Use get() when the response must be fresh.
        """
        cached = self._read_cache(f"{API_BASE}{path}")
        if cached and "data" in cached:
            return cached["data"]
        return None

    def get(self, path: str) -> object:
        """GET a public API path and return the response's `data` value."""
        url = f"{API_BASE}{path}"
        cached = self._read_cache(url)
        headers: dict[str, str] = {}
        if cached and cached.get("etag"):
            headers["If-None-Match"] = cached["etag"]

        response: requests.Response | None = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = self.session.get(url, headers=headers, timeout=self.timeout)
            except requests.Timeout:
                raise MediuxError(f"Mediux did not answer within {self.timeout}s: {url}")
            except requests.RequestException as exc:
                raise MediuxError(f"Could not reach Mediux: {exc}")

            self._log(f"GET {url} -> {response.status_code}")

            if response.status_code == 304:
                if cached and "data" in cached:
                    self._log("using cached response (304)")
                    return cached["data"]
                headers.pop("If-None-Match", None)
                continue

            if response.status_code in {429, 503}:
                wait = self._retry_delay(response)
                if wait is None or wait > self.max_wait or attempt == MAX_ATTEMPTS:
                    hint = (
                        f"Mediux asked to wait {wait}s before retrying."
                        if wait is not None
                        else "Mediux returned no Retry-After header."
                    )
                    raise MediuxError(
                        f"Mediux is rate limiting or unavailable ({response.status_code}). {hint} "
                        "Try again later.",
                        code="request.rateLimited" if response.status_code == 429 else "service.unavailable",
                        status=response.status_code,
                    )
                self._log(f"waiting {wait}s as Mediux requested")
                time.sleep(wait)
                continue

            break

        if response is None:  # pragma: no cover - loop always sets it or raises
            raise MediuxError("No response from Mediux")

        payload = self._json(response)
        if response.status_code == 200:
            if not isinstance(payload, dict) or "data" not in payload:
                raise MediuxError("Mediux returned an unexpected response without a data envelope.")
            etag = response.headers.get("ETag")
            if etag:
                self._write_cache(url, etag, payload["data"])
            return payload["data"]

        raise self._error(response, payload)

    @staticmethod
    def _json(response: requests.Response) -> dict | None:
        try:
            payload = response.json()
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    def _error(self, response: requests.Response, payload: dict | None) -> MediuxError:
        error = (payload or {}).get("error") or {}
        code = error.get("code")
        message = error.get("message") or response.reason or f"HTTP {response.status_code}"
        request_id = error.get("requestId") or response.headers.get("cf-ray")
        detail = f"{code}: {message}" if code else f"HTTP {response.status_code}: {message}"
        if request_id:
            detail += f" (request {request_id})"
        return MediuxError(
            detail,
            code=code,
            status=response.status_code,
            request_id=request_id,
        )


# ---------------------------------------------------------------------------
# URL and set resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    set_id: str
    url: str


def parse_target(value: str) -> Target:
    """Accept a Mediux set URL or a bare set ID."""
    value = value.strip()
    if not value:
        raise UserError("Empty set URL.")

    if RE_DIGITS.fullmatch(value):
        return Target(value, f"{SITE_BASE}/sets/{value}")

    parsed = urlparse(value if "://" in value else f"https://{value}")
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")

    # mediux.pro links still arrive from old notes and files; the ID is the same,
    # and everything this script emits points at mediux.io.
    if host in {"mediux.io", "www.mediux.io", "mediux.pro", "www.mediux.pro"}:
        match = RE_SET_ID_IN_URL.fullmatch(path)
        if match:
            return Target(match.group(1), f"{SITE_BASE}/sets/{match.group(1)}")
        raise UserError(
            f"Not a Mediux set URL: {value}\n"
            f"Expected https://mediux.io/sets/XXXXX"
        )

    if "theposterdb.com" in host:
        raise UserError(
            "TPDb sets are not handled by this script; it reads Mediux sets only."
        )

    raise UserError(
        f"Unsupported URL: {value}\n"
        f"Use a Mediux set URL such as https://mediux.io/sets/13032"
    )


@dataclass(frozen=True)
class SetRef:
    kind: str
    data: dict


def fetch_set(client: MediuxClient, set_id: str) -> SetRef:
    """Find which kind of set an ID is and return its API payload."""
    for kind, route in SUPPORTED_SET_KINDS:
        try:
            data = client.get(f"/{route}/{set_id}")
        except MediuxError as exc:
            if exc.is_missing:
                continue
            raise
        if isinstance(data, dict) and data.get("kind") == f"{kind}Set":
            return SetRef(kind, data)

    for kind, route in OTHER_SET_KINDS:
        try:
            data = client.get(f"/{route}/{set_id}")
        except MediuxError as exc:
            if exc.is_missing:
                continue
            raise
        if not (isinstance(data, dict) and data.get("kind") == f"{kind}Set"):
            continue
        raise UserError(
            f"Mediux set {set_id} is a {kind} set, which has no Kometa equivalent.\n"
            "This script handles show, movie and collection sets."
        )

    raise UserError(f"No Mediux set with ID {set_id} was found.")


# ---------------------------------------------------------------------------
# Media model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Asset:
    id: str
    extension: str
    language: str | None = None
    edition: str | None = None

    @property
    def url(self) -> str:
        # Kometa downloads the file and hands a full-size poster to Plex, so use
        # the original rather than a resized AVIF.
        return f"{IMG_BASE}/assets/original/{self.id}.{self.extension}"


@dataclass(frozen=True)
class Episode:
    number: int
    titlecard: Asset | None


@dataclass(frozen=True)
class Season:
    number: int
    poster: Asset | None
    episodes: tuple[Episode, ...] = ()


@dataclass(frozen=True)
class Media:
    kind: str
    mediux_id: int
    title: str
    year: int | None
    tmdb_id: str | None
    tvdb_id: str | None
    imdb_id: str | None
    poster: Asset | None
    backdrop: Asset | None
    logo: Asset | None
    seasons: tuple[Season, ...] = ()
    members: tuple[Media, ...] = ()
    provider_ids_missing: bool = False

    @property
    def label(self) -> str:
        if self.kind == "collection" or not self.year:
            return self.title
        return f"{self.title} ({self.year})"

    @property
    def metadata_key(self) -> str:
        # Kometa matches shows by TVDb ID and movies/collections by TMDb ID. When a
        # show has no TVDb ID, Kometa also accepts its IMDb ID as the metadata key.
        if self.kind == "show":
            return self.tvdb_id or self.imdb_id or self.tmdb_id or str(self.mediux_id)
        return self.tmdb_id or str(self.mediux_id)

    @property
    def metadata_provider(self) -> str:
        """The provider that owns `metadata_key`, for filenames and comments."""
        if self.kind == "show":
            if self.tvdb_id:
                return "tvdb"
            if self.imdb_id:
                return "imdb"
            if self.tmdb_id:
                return "tmdb"
        elif self.tmdb_id:
            return "tmdb"
        return "mediux"


def parse_asset(raw: object) -> Asset | None:
    """Build an Asset from an API image object, or None when absent."""
    if not isinstance(raw, dict):
        return None
    image_id = raw.get("id")
    extension = raw.get("extension")
    if not image_id or not extension:
        return None
    return Asset(
        id=str(image_id),
        extension=str(extension).lower(),
        language=raw.get("language"),
        edition=raw.get("edition"),
    )


def parse_episodes(raw_episodes: object) -> tuple[Episode, ...]:
    if not isinstance(raw_episodes, list):
        return ()
    episodes: dict[int, Episode] = {}
    for raw in raw_episodes:
        if not isinstance(raw, dict):
            continue
        number = raw.get("episodeNumber")
        if not isinstance(number, int):
            continue
        episodes[number] = Episode(number=number, titlecard=parse_asset(raw.get("titlecard")))
    return tuple(episodes[number] for number in sorted(episodes))


def parse_seasons(raw_seasons: object) -> tuple[Season, ...]:
    if not isinstance(raw_seasons, list):
        return ()
    seasons: dict[int, Season] = {}
    for raw in raw_seasons:
        if not isinstance(raw, dict):
            continue
        number = raw.get("seasonNumber")
        if not isinstance(number, int):
            continue
        seasons[number] = Season(
            number=number,
            poster=parse_asset(raw.get("poster")),
            episodes=parse_episodes(raw.get("episodes")),
        )
    return tuple(seasons[number] for number in sorted(seasons))


def to_year(value: object, *date_fields: str, payload: dict) -> int | None:
    if isinstance(value, int):
        return value
    for field_name in date_fields:
        date_value = payload.get(field_name)
        if isinstance(date_value, str) and len(date_value) >= 4 and date_value[:4].isdigit():
            return int(date_value[:4])
    return None


def get_object(client: MediuxClient, path: str) -> dict:
    data = client.get(path)
    if not isinstance(data, dict):
        raise MediuxError(f"Mediux returned an unexpected response for {path}.")
    return data


def media_from_set(ref: SetRef) -> Media:
    """Build the Media described by a set, before provider IDs are read."""
    set_data = ref.data

    if ref.kind == "show":
        raw = set_data.get("show")
        if not isinstance(raw, dict) or "id" not in raw:
            raise UserError("The set does not include a show.")
        return Media(
            kind="show",
            mediux_id=int(raw["id"]),
            title=str(raw.get("title") or f"Show {raw['id']}"),
            year=to_year(raw.get("year"), "firstAirDate", payload=raw),
            tmdb_id=None,
            tvdb_id=None,
            imdb_id=None,
            poster=parse_asset(raw.get("poster")),
            backdrop=parse_asset(raw.get("backdrop")),
            logo=parse_asset(raw.get("logo")),
            seasons=parse_seasons(raw.get("seasons")),
        )

    if ref.kind == "movie":
        raw = set_data.get("movie")
        if not isinstance(raw, dict) or "id" not in raw:
            raise UserError("The set does not include a movie.")
        return Media(
            kind="movie",
            mediux_id=int(raw["id"]),
            title=str(raw.get("title") or f"Movie {raw['id']}"),
            year=to_year(raw.get("year"), "releaseDate", payload=raw),
            tmdb_id=None,
            tvdb_id=None,
            imdb_id=None,
            poster=parse_asset(raw.get("poster")),
            backdrop=parse_asset(raw.get("backdrop")),
            logo=parse_asset(raw.get("logo")),
        )

    if ref.kind == "collection":
        raw = set_data.get("collection")
        if not isinstance(raw, dict) or "id" not in raw:
            raise UserError("The set does not include a collection.")
        members = tuple(
            member_from_set(member)
            for member in raw.get("movies") or []
            if isinstance(member, dict) and "id" in member
        )
        return Media(
            kind="collection",
            mediux_id=int(raw["id"]),
            title=str(raw.get("title") or f"Collection {raw['id']}"),
            year=to_year(raw.get("year"), "firstReleaseDate", payload=raw),
            tmdb_id=None,
            tvdb_id=None,
            imdb_id=None,
            poster=parse_asset(raw.get("poster")),
            backdrop=parse_asset(raw.get("backdrop")),
            logo=parse_asset(raw.get("logo")),
            members=members,
        )

    raise UserError(f"Unsupported set kind: {ref.kind}")  # pragma: no cover


def member_from_set(raw: dict) -> Media:
    """One movie object inside a collection set."""
    return Media(
        kind="movie",
        mediux_id=int(raw["id"]),
        title=str(raw.get("title") or f"Movie {raw['id']}"),
        year=to_year(raw.get("year"), "releaseDate", payload=raw),
        tmdb_id=None,
        tvdb_id=None,
        imdb_id=None,
        poster=parse_asset(raw.get("poster")),
        backdrop=parse_asset(raw.get("backdrop")),
        logo=parse_asset(raw.get("logo")),
    )


def with_external_ids(client: MediuxClient, media: Media) -> Media:
    """Read the title's provider IDs. A removed title is kept, with a warning flag."""
    family = {"show": "shows", "movie": "movies", "collection": "collections"}[media.kind]
    try:
        detail = get_object(client, f"/{family}/{media.mediux_id}")
    except MediuxError as exc:
        if not exc.is_missing:
            raise
        return replace(media, provider_ids_missing=True)

    external = detail.get("externalIds") or {}
    return replace(
        media,
        title=str(detail.get("title") or media.title),
        tmdb_id=_as_id(external.get("tmdb")),
        tvdb_id=_as_id(external.get("tvdb")),
        imdb_id=_as_id(external.get("imdb")),
        provider_ids_missing=False,
    )


def _as_id(value: object) -> str | None:
    if value is None or value == "":
        return None
    return str(value)


# ---------------------------------------------------------------------------
# YAML rendering
# ---------------------------------------------------------------------------


def comment(value: object) -> str:
    return re.sub(r"\s+", " ", str(value)).strip()


def quoted(value: str) -> str:
    # JSON string escaping is valid YAML double-quoted scalar syntax.
    return json.dumps(value, ensure_ascii=False)


def render_header(target: Target, *, warnings: list[str]) -> list[str]:
    """The source comment the rest of the repo uses, plus any warnings."""
    lines = [
        "# Posters from:",
        f"# {target.url}",
    ]
    lines += [f"# WARNING: {comment(warning)}" for warning in warnings]
    return lines


def asset_lines(asset: Asset | None, key: str, *, indent: str) -> list[str]:
    if asset is None:
        return []
    return [f"{indent}{key}: {quoted(asset.url)}"]


def render_metadata_entries(
    entries: list[Media],
    *,
    header: list[str],
    include_backdrops: bool,
    include_logos: bool,
    include_titlecards: bool,
) -> str:
    lines = [*header, "", "metadata:", ""]
    for media in entries:
        lines.append(f"  {media.metadata_key}: # {comment(media.label)}")
        lines += asset_lines(media.poster, "url_poster", indent="    ")
        if include_backdrops:
            lines += asset_lines(media.backdrop, "url_background", indent="    ")
        if include_logos:
            lines += asset_lines(media.logo, "url_logo", indent="    ")

        seasons = []
        for season in media.seasons:
            episodes = (
                [episode for episode in season.episodes if episode.titlecard]
                if include_titlecards
                else []
            )
            if season.poster or episodes:
                seasons.append((season, episodes))

        if seasons:
            lines.append("    seasons:")
            for season, episodes in seasons:
                lines.append(f"      {season.number}:")
                lines += asset_lines(season.poster, "url_poster", indent="        ")
                if episodes:
                    lines.append("        episodes:")
                    for episode in episodes:
                        lines.append(f"          {episode.number}:")
                        lines += asset_lines(
                            episode.titlecard, "url_poster", indent="            "
                        )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Artifact:
    folder: str  # metadata sub-folder: "movies" or "shows"
    filename: str
    content: str


def sanitize_filename(name: str) -> str:
    name = RE_UNSAFE_FILENAME.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    name = name[:150].rstrip(" .")
    if not name:
        name = "untitled"
    if name.split(".", 1)[0].upper() in RESERVED_FILENAMES:
        name = f"_{name}"
    return name


def suggested_filename(media: Media) -> str:
    base = media.title
    if media.year:
        base = f"{base} ({media.year})"
    provider_key = f"{{{media.metadata_provider}-{media.metadata_key}}}"
    return sanitize_filename(f"{base} {provider_key}") + ".yml"


def media_warnings(media: Media) -> list[str]:
    """Warnings for one media entry, based on the IDs Kometa will match on."""
    warnings: list[str] = []

    if media.provider_ids_missing:
        warnings.append(
            "Mediux has no title record for this media (it may have been removed), so the "
            "TVDb/TMDb/IMDb ID could not be read. The Mediux ID is used as the metadata "
            "key and Kometa may not match it."
        )
    elif media.kind == "show" and not media.tvdb_id and not media.imdb_id:
        if media.tmdb_id:
            warnings.append(
                "Mediux has no TVDb or IMDb ID for this show. Kometa matches shows by "
                "TVDb ID, so this entry may not apply."
            )
        else:
            warnings.append(
                "Mediux has no TVDb, IMDb or TMDb ID for this show; the Mediux ID is used "
                "as the metadata key and Kometa will probably not match it."
            )
    elif media.kind == "movie" and not media.tmdb_id:
        warnings.append(
            "Mediux has no TMDb ID for this movie; the Mediux ID is used as the "
            "metadata key and may not match Kometa's TMDb lookup."
        )

    return warnings


def has_output_art(
    media: Media,
    *,
    include_backdrops: bool,
    include_logos: bool,
    include_titlecards: bool,
) -> bool:
    """Whether this media would produce at least one asset in its YAML file."""
    return (
        media.poster is not None
        or any(season.poster is not None for season in media.seasons)
        or (include_backdrops and media.backdrop is not None)
        or (include_logos and media.logo is not None)
        or (include_titlecards and count_titlecards(media) > 0)
    )


def build_artifacts(
    ref: SetRef,
    target: Target,
    media: Media,
    *,
    include_backdrops: bool,
    include_logos: bool,
    include_titlecards: bool,
    anime: bool = False,
) -> list[Artifact]:
    movie_folder = "anime-movies" if anime else "movies"
    show_folder = "anime" if anime else "shows"

    if ref.kind == "collection":
        # Collection files are intentionally not generated. Each member movie
        # with artwork gets its own metadata file instead.
        artifacts: list[Artifact] = []
        for member in media.members:
            if not has_output_art(
                member,
                include_backdrops=include_backdrops,
                include_logos=include_logos,
                include_titlecards=include_titlecards,
            ):
                continue
            artifacts.append(
                Artifact(
                    folder=movie_folder,
                    filename=suggested_filename(member),
                    content=render_metadata_entries(
                        [member],
                        header=render_header(target, warnings=media_warnings(member)),
                        include_backdrops=include_backdrops,
                        include_logos=include_logos,
                        include_titlecards=include_titlecards,
                    ),
                )
            )
        return artifacts

    folder = show_folder if media.kind == "show" else movie_folder
    return [
        Artifact(
            folder=folder,
            filename=suggested_filename(media),
            content=render_metadata_entries(
                [media],
                header=render_header(target, warnings=media_warnings(media)),
                include_backdrops=include_backdrops,
                include_logos=include_logos,
                include_titlecards=include_titlecards,
            ),
        )
    ]


def default_metadata_dir() -> Path:
    """The config's data/metadata folder, next to this script's scripts/ folder."""
    return Path(__file__).resolve().parent.parent / "data" / "metadata"


def unique_filename(folder: str, filename: str, used: set[tuple[str, str]]) -> str:
    """Avoid two targets in one run writing over each other."""
    stem, suffix = os.path.splitext(filename)
    candidate = filename
    counter = 2
    while (folder, candidate.casefold()) in used:
        candidate = f"{stem} ({counter}){suffix}"
        counter += 1
    used.add((folder, candidate.casefold()))
    return candidate


def write_artifact(
    artifact: Artifact,
    metadata_dir: Path,
    *,
    dry_run: bool,
    used: set[tuple[str, str]],
) -> tuple[Path, str]:
    filename = unique_filename(artifact.folder, artifact.filename, used)
    path = metadata_dir / artifact.folder / filename
    existed = path.exists()
    if dry_run:
        return path, "would write"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(artifact.content, encoding="utf-8")
    return path, "updated" if existed else "wrote"


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def count_titlecards(media: Media) -> int:
    return sum(
        1
        for season in media.seasons
        for episode in season.episodes
        if episode.titlecard
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Write Kometa metadata YAML for a Mediux set into data/metadata/.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            """\
            Examples:
              %(prog)s https://mediux.io/sets/13032
              %(prog)s https://mediux.pro/sets/13032
              %(prog)s 13032 --backdrops --logos
              %(prog)s 45123 --titlecards
              %(prog)s https://mediux.io/sets/46522 --dry-run

            Metadata files are written under data/metadata/movies/ and
            data/metadata/shows/; --anime switches those to anime-movies/ and
            anime/. Collection files are never written: a collection set
            produces one metadata file per member movie.
            """
        ),
    )
    parser.add_argument("urls", nargs="+", metavar="URL", help="Mediux set URL or set ID (repeatable)")
    parser.add_argument("--backdrops", action="store_true", help="Also include url_background")
    parser.add_argument("--logos", action="store_true", help="Also include url_logo")
    parser.add_argument(
        "--titlecards",
        action="store_true",
        help="Include episode titlecards under each season",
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
    parser.add_argument("--no-cache", action="store_true", help="Do not read or write the response cache")
    parser.add_argument(
        "--max-wait",
        type=int,
        default=MAX_RETRY_WAIT,
        metavar="SECONDS",
        help=f"Longest Retry-After to wait out (default: {MAX_RETRY_WAIT})",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Log API requests to stderr")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def process_target(
    client: MediuxClient,
    target: Target,
    args: argparse.Namespace,
) -> tuple[SetRef, Media, list[Artifact]]:
    ref = fetch_set(client, target.set_id)
    media = media_from_set(ref)
    media = with_external_ids(client, media)
    if media.members:
        media = replace(
            media,
            members=tuple(
                with_external_ids(client, member)
                if has_output_art(
                    member,
                    include_backdrops=args.backdrops,
                    include_logos=args.logos,
                    include_titlecards=args.titlecards,
                )
                else member
                for member in media.members
            ),
        )
    artifacts = build_artifacts(
        ref,
        target,
        media,
        include_backdrops=args.backdrops,
        include_logos=args.logos,
        include_titlecards=args.titlecards,
        anime=args.anime,
    )
    if not artifacts:
        if ref.kind == "collection":
            raise NoArtworkError(
                f"Mediux set {target.set_id} has no member movie artwork to write.\n"
                "Collection files are not generated; try --backdrops or --logos if the "
                "set holds other artwork."
            )
        raise NoArtworkError(
            f"Mediux set {target.set_id} has no artwork that this run would write.\n"
            "Try --backdrops, --logos or --titlecards if the set holds other artwork."
        )
    return ref, media, artifacts


def info(message: str = "") -> None:
    """Progress and reminders go to stderr; stdout is left unused."""
    sys.stdout.flush()
    print(message, file=sys.stderr)


def describe(target: Target, ref: SetRef, media: Media, *, titlecards: bool) -> None:
    set_data = ref.data
    info(f"Mediux set {target.set_id}: {set_data.get('title') or '(untitled)'} [{ref.kind}]")
    info(f"  Media: {media.label}")
    creator = (set_data.get("creator") or {}).get("username")
    if creator:
        info(f"  Creator: {creator}")
    ids = " | ".join(
        part
        for part in (
            f"TMDb {media.tmdb_id}" if media.tmdb_id else "",
            f"TVDb {media.tvdb_id}" if media.tvdb_id else "",
            f"IMDb {media.imdb_id}" if media.imdb_id else "",
        )
        if part
    )
    if ids:
        info(f"  IDs: {ids}")
    elif media.provider_ids_missing:
        info("  IDs: unavailable (Mediux has no title record for this media)")
    details = []
    if media.poster:
        details.append("poster")
    season_posters = sum(1 for season in media.seasons if season.poster)
    if season_posters:
        details.append(f"{season_posters} season poster(s)")
    member_posters = sum(1 for member in media.members if member.poster)
    if member_posters:
        details.append(f"{member_posters} member movie poster(s)")
    if media.backdrop:
        details.append("backdrop")
    if media.logo:
        details.append("logo")
    titlecard_count = count_titlecards(media)
    if titlecard_count:
        details.append(f"{titlecard_count} titlecard(s)")
    info(f"  Artwork: {', '.join(details) if details else 'none'}")
    if titlecard_count and not titlecards:
        info(f"  Note: pass --titlecards to include the {titlecard_count} titlecard(s).")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        targets = [parse_target(url) for url in args.urls]
    except UserError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1

    client = MediuxClient(
        use_cache=not args.no_cache,
        max_wait=args.max_wait,
        verbose=args.verbose,
    )

    failures = 0
    used: set[tuple[str, str]] = set()

    for index, target in enumerate(targets, start=1):
        if len(targets) > 1:
            info(f"[{index}/{len(targets)}] {target.url}")
        try:
            ref, media, artifacts = process_target(client, target, args)
        except (UserError, MediuxError) as exc:
            print(f"[error] {exc}", file=sys.stderr)
            failures += 1
            continue

        describe(target, ref, media, titlecards=args.titlecards)
        if ref.kind == "collection":
            info("  Collection file: skipped; writing each member movie separately.")
        for artifact in artifacts:
            path, verb = write_artifact(
                artifact,
                args.metadata_dir,
                dry_run=args.dry_run,
                used=used,
            )
            info(f"  {verb}: {display_path(path)}")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
