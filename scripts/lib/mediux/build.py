"""Turn a Mediux set into TitleEntry objects, with warnings and a summary."""

from __future__ import annotations

from dataclasses import replace

from ..console import info
from ..errors import NoArtworkError
from ..ids import ProviderIds
from ..model import ArtOptions, TitleEntry, has_artwork
from ..cli import Target
from .client import MediuxClient
from .models import MediuxTitle, SetRef, parse_external_ids, title_from_set


def with_ids(client: MediuxClient, title: MediuxTitle) -> MediuxTitle:
    """Read the title's provider IDs. A removed title is kept, with a warning flag."""
    detail = client.title_detail(title.kind, title.mediux_id)
    if detail is None:
        return replace(title, ids_missing=True)
    return replace(
        title,
        title=str(detail.get("title") or title.title),
        ids=parse_external_ids(detail),
        ids_missing=False,
    )


def load_title(client: MediuxClient, ref: SetRef, options: ArtOptions) -> MediuxTitle:
    """The set's title with IDs. Collection members are only looked up if they will be written."""
    title = with_ids(client, title_from_set(ref))
    if title.members:
        members = tuple(
            with_ids(client, member) if has_artwork(member, options) else member
            for member in title.members
        )
        title = replace(title, members=members)
    return title


def title_warnings(title: MediuxTitle) -> list[str]:
    """Warnings based on the IDs Kometa will match on."""
    if title.ids_missing:
        return [
            "Mediux has no title record for this media (it may have been removed), so the "
            "TVDb/TMDb/IMDb ID could not be read. The Mediux ID is used as the metadata "
            "key and Kometa may not match it."
        ]
    ids = title.ids
    if title.kind == "show" and not ids.tvdb and not ids.imdb:
        if ids.tmdb:
            return [
                "Mediux has no TVDb or IMDb ID for this show. Kometa matches shows by "
                "TVDb ID, so this entry may not apply."
            ]
        return [
            "Mediux has no TVDb, IMDb or TMDb ID for this show; the Mediux ID is used "
            "as the metadata key and Kometa will probably not match it."
        ]
    if title.kind == "movie" and not ids.tmdb and not ids.imdb:
        return [
            "Mediux has no TMDb or IMDb ID for this movie; the Mediux ID is used as the "
            "metadata key and may not match Kometa's lookup."
        ]
    return []


def entry_from_title(title: MediuxTitle, source_url: str) -> TitleEntry:
    provider, key = title.ids.preferred(title.kind) or ("mediux", str(title.mediux_id))
    known = replace(title.ids, mediux=str(title.mediux_id))
    return TitleEntry(
        kind=title.kind,
        provider=provider,
        key=key,
        label=title.label,
        source_url=source_url,
        poster=title.poster,
        backdrop=title.backdrop,
        logo=title.logo,
        seasons=title.seasons,
        warnings=tuple(title_warnings(title)),
        aliases=known.alias_keys(title.kind),
    )


def build_entries(
    ref: SetRef, title: MediuxTitle, target: Target, options: ArtOptions
) -> list[TitleEntry]:
    """Entries with artwork this run would write.

    Collection files are never generated; every member movie with artwork gets
    its own entry, so a collection set is never grouped into a single file.
    """
    titles = title.members if ref.kind == "collection" else (title,)
    return [
        entry_from_title(item, target.url) for item in titles if has_artwork(item, options)
    ]


def no_artwork_error(ref: SetRef, target: Target) -> NoArtworkError:
    if ref.kind == "collection":
        return NoArtworkError(
            f"Mediux set {target.set_id} has no member movie artwork to write.\n"
            "Collection files are not generated; try --backdrops or --logos if the "
            "set holds other artwork."
        )
    return NoArtworkError(
        f"Mediux set {target.set_id} has no artwork that this run would write.\n"
        "Try --backdrops, --logos or --titlecards if the set holds other artwork."
    )


def describe(target: Target, ref: SetRef, title: MediuxTitle, options: ArtOptions) -> None:
    data = ref.data
    info(f"Mediux set {target.set_id}: {data.get('title') or '(untitled)'} [{ref.kind}]")
    info(f"  Media: {title.label}")
    creator = (data.get("creator") or {}).get("username")
    if creator:
        info(f"  Creator: {creator}")

    ids = title.ids.summary()
    if ids:
        info(f"  IDs: {ids}")
    elif title.ids_missing:
        info("  IDs: unavailable (Mediux has no title record for this media)")

    details = []
    if title.poster:
        details.append("poster")
    if season_posters := sum(1 for season in title.seasons if season.poster):
        details.append(f"{season_posters} season poster(s)")
    if member_posters := sum(1 for member in title.members if member.poster):
        details.append(f"{member_posters} member movie poster(s)")
    if title.backdrop:
        details.append("backdrop")
    if title.logo:
        details.append("logo")
    if title.titlecards:
        details.append(f"{title.titlecards} titlecard(s)")
    info(f"  Artwork: {', '.join(details) if details else 'none'}")
    if title.titlecards and not options.titlecards:
        info(f"  Note: pass --titlecards to include the {title.titlecards} titlecard(s).")
