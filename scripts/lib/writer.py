"""Writing metadata files and removing generated duplicates.

The provider a title is keyed on can change between runs: a show may be written
with an IMDb key before its TVDb ID is known, then again with a TVDb key. Left
alone, that produces two files for the same title, which Kometa reads as two
entries. write_metadata_file() writes the new file and removes generated files
in the same folder whose filename carries any of the title's other known
provider IDs.

Removal only happens when the old file looks like one of these scripts wrote it
(the "# Posters from:" header and a single matching metadata key) and the new
file has at least as much artwork, so a rerun without --backdrops, --logos or
--titlecards does not silently drop artwork.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .console import info, warn
from .model import ArtOptions, TitleEntry
from .naming import provider_filename, unique_filename
from .paths import display_path
from .render import render_entry

RE_ASSET_LINE = re.compile(r"^\s+(url_poster|url_background|url_logo):", re.MULTILINE)
RE_METADATA_KEY = re.compile(r"^  (?P<key>[^\s#][^:]*):", re.MULTILINE)
ASSET_FIELDS = ("url_poster", "url_background", "url_logo")


@dataclass(frozen=True)
class Artifact:
    """One metadata file to write."""

    folder: str  # metadata sub-folder, such as "movies" or "shows"
    filename: str
    content: str
    aliases: frozenset[str] = frozenset()


@dataclass(frozen=True)
class WriteResult:
    path: Path
    verb: str
    removed: tuple[Path, ...] = ()
    warnings: tuple[str, ...] = ()


def folder_for(kind: str, *, anime: bool) -> str:
    if kind == "show":
        return "anime" if anime else "shows"
    return "anime-movies" if anime else "movies"


def artifact_for(entry: TitleEntry, options: ArtOptions, *, anime: bool) -> Artifact:
    return Artifact(
        folder=folder_for(entry.kind, anime=anime),
        filename=provider_filename(entry.label, entry.provider, entry.key),
        content=render_entry(entry, options),
        aliases=entry.aliases,
    )


# ---------------------------------------------------------------------------
# Duplicate detection
# ---------------------------------------------------------------------------


def _asset_counts(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name in RE_ASSET_LINE.findall(text):
        counts[name] = counts.get(name, 0) + 1
    return counts


def _is_generated(text: str) -> bool:
    return text.lstrip("\ufeff").startswith("# Posters from:") and "metadata:" in text


def _metadata_keys(text: str) -> list[str]:
    return [match.group("key").strip() for match in RE_METADATA_KEY.finditer(text)]


def _shortfall(old: dict[str, int], new: dict[str, int]) -> str:
    parts = []
    for field in ASSET_FIELDS:
        difference = old.get(field, 0) - new.get(field, 0)
        if difference > 0:
            parts.append(f"{difference} more {field}")
    return ", ".join(parts)


def _candidate_files(folder_path: Path, aliases: frozenset[str], target: Path) -> dict[Path, str]:
    """Map files named for another provider ID of this title to that ID."""
    candidates: dict[Path, str] = {}
    for alias in aliases:
        if "-" not in alias:
            continue
        key = alias.split("-", 1)[1]
        for candidate in folder_path.glob(f"*{{{alias}}}.yml"):
            if candidate.name.casefold() != target.name.casefold():
                candidates.setdefault(candidate, key)
    return candidates


def plan_duplicate_removal(
    target: Path, aliases: frozenset[str], new_content: str
) -> tuple[list[Path], list[str]]:
    """Return (files safe to remove, warnings for files left in place)."""
    new_counts = _asset_counts(new_content)
    safe: list[Path] = []
    warnings: list[str] = []

    for candidate, key in _candidate_files(target.parent, aliases, target).items():
        try:
            old = candidate.read_text("utf-8")
        except OSError as exc:
            warnings.append(f"could not read {candidate.name}: {exc}")
            continue
        if not _is_generated(old):
            warnings.append(f"left {candidate.name} in place: it does not look like a generated file.")
        elif _metadata_keys(old) != [key]:
            warnings.append(f"left {candidate.name} in place: it does not hold only the {key} entry.")
        elif shortfall := _shortfall(_asset_counts(old), new_counts):
            warnings.append(
                f"left {candidate.name} in place: it has {shortfall} than this run would "
                "write. Rerun with the same flags or remove it manually."
            )
        else:
            safe.append(candidate)
    return safe, warnings


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(content, encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def write_metadata_file(
    artifact: Artifact,
    *,
    metadata_dir: Path,
    dry_run: bool,
    used: set[tuple[str, str]],
) -> WriteResult:
    """Write one metadata file and remove generated duplicates for the same title."""
    filename = unique_filename(artifact.folder, artifact.filename, used)
    path = metadata_dir / artifact.folder / filename
    existed = path.exists()

    safe, warnings = plan_duplicate_removal(path, artifact.aliases, artifact.content)
    if not dry_run:
        _write_atomic(path, artifact.content)

    removed: list[Path] = []
    for candidate in safe:
        if not dry_run:
            try:
                candidate.unlink()
            except OSError as exc:
                warnings.append(f"could not remove {candidate.name}: {exc}")
                continue
        removed.append(candidate)

    verb = "would write" if dry_run else ("updated" if existed else "wrote")
    return WriteResult(path, verb, tuple(removed), tuple(warnings))


def write_metadata_artifacts(
    artifacts: list[Artifact],
    *,
    metadata_dir: Path,
    dry_run: bool,
    used: set[tuple[str, str]],
) -> None:
    """Write each artifact and report what happened and what was removed."""
    for artifact in artifacts:
        result = write_metadata_file(
            artifact, metadata_dir=metadata_dir, dry_run=dry_run, used=used
        )
        info(f"  {result.verb}: {display_path(result.path)}")
        action = "would remove" if dry_run else "removed"
        for removed in result.removed:
            info(f"  {action} duplicate: {display_path(removed)}")
        for message in result.warnings:
            warn(message)
