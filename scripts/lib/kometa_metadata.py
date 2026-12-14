"""Shared helpers for the Kometa metadata scripts.

Both mediux_to_kometa.py and tpdb_to_kometa.py turn a source set into one
metadata file per title, named "<Title> (<Year>) {<provider>-<id>}.yml". This
module owns the parts that do not depend on where the artwork came from: error
types, filename and provider-key helpers, the YAML scalar helpers, the artifact
model, paths, the cache directory, progress output, and the writer.

The provider a title is keyed on can change between runs: a show may be written
with an IMDb key before its TVDb ID is known, then again with a TVDb key. Left
alone, that produces two files for the same title, which Kometa reads as two
entries. write_metadata_file() writes the new file and removes generated files
in the same folder whose filename carries any of the title's other known provider
IDs. Removal only happens when the old file looks like one of these scripts wrote
it (the "# Posters from:" header and a single matching metadata key) and the new
file has at least as much artwork, so a rerun without --backdrops, --logos or
--titlecards does not silently drop artwork.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

RESERVED_FILENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{n}" for n in range(1, 10)),
    *(f"LPT{n}" for n in range(1, 10)),
}

RE_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RE_ASSET_LINE = re.compile(r"^\s+(url_poster|url_background|url_logo):", re.MULTILINE)
RE_METADATA_KEY = re.compile(r"^  (?P<key>[^\s#][^:]*):", re.MULTILINE)


class UserError(RuntimeError):
    """A problem the user can fix (bad URL, unsupported set, no usable artwork)."""


class NoArtworkError(UserError):
    """The source set holds no artwork this run would write."""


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


def sanitize_filename(name: str) -> str:
    name = RE_UNSAFE_FILENAME.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    name = name[:150].rstrip(" .")
    if not name:
        name = "untitled"
    if name.split(".", 1)[0].upper() in RESERVED_FILENAMES:
        name = f"_{name}"
    return name


def provider_filename(label: str, provider: str, key: str) -> str:
    """The "<Title> (<Year>) {<provider>-<id>}.yml" filename for a title."""
    return sanitize_filename(f"{label} {{{provider}-{key}}}") + ".yml"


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


def provider_alias_keys(
    *,
    tmdb_id: str | None = None,
    tvdb_id: str | None = None,
    imdb_id: str | None = None,
    mediux_id: str | int | None = None,
) -> frozenset[str]:
    """Provider keys a title may already have been written under."""
    keys = set()
    for provider, value in (
        ("tmdb", tmdb_id),
        ("tvdb", tvdb_id),
        ("imdb", imdb_id),
        ("mediux", mediux_id),
    ):
        if value:
            keys.add(f"{provider}-{value}")
    return frozenset(keys)


def comment(value: object) -> str:
    """Collapse whitespace for a single-line YAML comment."""
    return re.sub(r"\s+", " ", str(value)).strip()


def quoted(value: str) -> str:
    """Quote a string as a YAML double-quoted scalar (JSON escaping)."""
    return json.dumps(value, ensure_ascii=False)


def default_metadata_dir() -> Path:
    """The config's data/metadata folder, beside the scripts/ folder."""
    return Path(__file__).resolve().parents[2] / "data" / "metadata"


def user_cache_dir(env_var: str, folder: str) -> Path:
    """The user cache directory for one script, honouring an env override."""
    override = os.environ.get(env_var)
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / folder
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / folder
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".cache") / folder


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def info(message: str = "") -> None:
    """Progress goes to stderr; stdout is left unused."""
    sys.stdout.flush()
    print(message, file=sys.stderr)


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
    for field in ("url_poster", "url_background", "url_logo"):
        difference = old.get(field, 0) - new.get(field, 0)
        if difference > 0:
            parts.append(f"{difference} more {field}")
    return ", ".join(parts)


def _duplicate_files(
    folder_path: Path,
    aliases: frozenset[str],
    target: Path,
) -> dict[Path, str]:
    """Map candidate alias files to the metadata key that identified them."""
    candidates: dict[Path, str] = {}
    for alias in aliases:
        if "-" not in alias:
            continue
        key = alias.split("-", 1)[1]
        for candidate in folder_path.glob(f"*{{{alias}}}.yml"):
            if candidate.name.casefold() == target.name.casefold():
                continue
            candidates.setdefault(candidate, key)
    return candidates


def write_metadata_file(
    *,
    folder: str,
    filename: str,
    content: str,
    aliases: frozenset[str],
    metadata_dir: Path,
    dry_run: bool,
    used: set[tuple[str, str]],
) -> WriteResult:
    """Write one metadata file and remove generated duplicates for the same title."""
    filename = unique_filename(folder, filename, used)
    folder_path = metadata_dir / folder
    path = folder_path / filename
    existed = path.exists()

    candidates = _duplicate_files(folder_path, aliases, path)
    new_counts = _asset_counts(content)
    safe: list[tuple[Path, str]] = []
    warnings: list[str] = []

    for candidate, key in candidates.items():
        try:
            old = candidate.read_text("utf-8")
        except OSError as exc:
            warnings.append(f"could not read {candidate.name}: {exc}")
            continue
        if not _is_generated(old):
            warnings.append(
                f"left {candidate.name} in place: it does not look like a generated file."
            )
            continue
        if _metadata_keys(old) != [key]:
            warnings.append(
                f"left {candidate.name} in place: it does not hold only the {key} entry."
            )
            continue
        shortfall = _shortfall(_asset_counts(old), new_counts)
        if shortfall:
            warnings.append(
                f"left {candidate.name} in place: it has {shortfall} than this run would "
                "write. Rerun with the same flags or remove it manually."
            )
            continue
        safe.append((candidate, key))

    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    removed: list[Path] = []
    for candidate, _key in safe:
        if dry_run:
            removed.append(candidate)
            continue
        try:
            candidate.unlink()
            removed.append(candidate)
        except OSError as exc:
            warnings.append(f"could not remove {candidate.name}: {exc}")

    verb = "would write" if dry_run else ("updated" if existed else "wrote")
    return WriteResult(
        path=path,
        verb=verb,
        removed=tuple(removed),
        warnings=tuple(warnings),
    )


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
            folder=artifact.folder,
            filename=artifact.filename,
            content=artifact.content,
            aliases=artifact.aliases,
            metadata_dir=metadata_dir,
            dry_run=dry_run,
            used=used,
        )
        info(f"  {result.verb}: {display_path(result.path)}")
        for removed in result.removed:
            action = "would remove" if dry_run else "removed"
            info(f"  {action} duplicate: {display_path(removed)}")
        for warning in result.warnings:
            print(f"[warning] {warning}", file=sys.stderr)
