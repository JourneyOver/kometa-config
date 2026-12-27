#!/usr/bin/env python3
"""
merge_data.py

Flatten each library's per-file metadata or collection YAML files into one YAML
file.

Every folder under ``data/metadata`` is one library's metadata source tree: one
YAML file per title, each holding a single ``metadata:`` map. Kometa reads one
file just as happily as it reads a folder, so this script writes each library's
entries to ``data/metadata/<library>-metadata.yml`` and leaves the source files
untouched.

Every folder under ``data/collections`` is one library's collection source tree:
one YAML file per collection, each holding ``external_templates:`` and a
``collections:`` map. The merged file is written to
``data/collections/<library>-collection.yml``, keeping the shared
``external_templates:`` block once at the top.

What is kept and what is dropped:

* Only the ``metadata:`` or ``collections:`` map is read, so the "# Poster
  from:" set link, TODOs and every other comment are not carried over. In
  collection files, the ``external_templates:`` block above ``collections:`` is
  kept once for the whole merged file.
* The title comment on an ID line (``  348: # Alien (1979)``) is kept, because
  it is what makes the merged metadata file readable.
* Commented-out content (a ``#      0:`` season, a whole commented title) goes
  with the other comments.
* Metadata entries are sorted by that title comment, and collection entries by
  their collection name, with accents and punctuation folded away, so the merged
  file reads like a catalogue and a re-run always produces the same bytes.

A duplicate ID or collection name inside one library is refused: YAML would keep
the last entry and silently lose the other one.

Usage::

    python scripts/merge_data.py                      # every library, both kinds
    python scripts/merge_data.py movies               # movies in both roots
    python scripts/merge_data.py metadata/movies      # one specific library
    python scripts/merge_data.py collections/anime    # one specific library
    python scripts/merge_data.py --dry-run            # show what would change
    python scripts/merge_data.py --check              # exit 1 if out of date

Exit codes: 0 success, 1 out of date (with ``--check``), 2 error.
"""

from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent  # repo root


@dataclass(frozen=True)
class Source:
    """One top-level data folder and the merged files it produces."""

    label: str
    root: Path
    map_key: str
    suffix: str


SOURCES = (
    Source("metadata", BASE / "data" / "metadata", "metadata", "-metadata.yml"),
    Source("collections", BASE / "data" / "collections", "collections", "-collection.yml"),
)

# The opening line of an entry: two spaces, a quoted or unquoted key, then an
# optional title comment, e.g. '  348: # Alien (1979)' or '  "Bleach":'.
ENTRY_RE = re.compile(
    r"""^  (?P<key>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s:#][^:]*?):(?:\s*#\s*(?P<name>.*))?$"""
)


def title_key(text: str) -> str:
    """Fold a title down to what it sorts by: no accents, no punctuation.

    Without this, 'Alien: Covenant' sorts before 'Alien Resurrection' and a
    superscript in 'Alien³' sorts after every 'Aliens'.
    """
    folded = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    folded = re.sub(r"[\W_]+", " ", folded.casefold()).strip()
    return folded or text.casefold()


def unquote_key(key: str) -> str:
    """The title behind a YAML map key, without its surrounding quotes."""
    key = key.strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in ("'", '"'):
        return key[1:-1].replace('\\"', '"').replace("\\'", "'")
    return key


# -- Data ---------------------------------------------------------------------

@dataclass
class Entry:
    """One title or collection: its key line and the body lines under it."""

    key: str
    name: str
    lines: list[str] = field(default_factory=list)
    source: Path | None = None

    @property
    def sort_key(self) -> tuple[str, str]:
        title = title_key(self.name) if self.name else title_key(unquote_key(self.key))
        return (title, title_key(self.key))

    def text(self) -> str:
        head = f"  {self.key}:"
        if self.name:
            head = f"{head} # {self.name}"
        return "\n".join([head, *self.lines])


class MergeError(Exception):
    """A source file cannot be merged."""


# -- Reading ------------------------------------------------------------------

def read_file(path: Path, map_key: str) -> tuple[list[Entry], list[str]]:
    """Return the entries of one source file and any non-comment prelude lines.

    Comments are removed, including commented-out entries and the poster source
    header. A prelude is content above the map, such as a collection file's
    ``external_templates:`` block.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as error:
        raise MergeError(f"cannot read {path.name}: {error.strerror}") from error

    lines = text.splitlines()
    marker = f"{map_key}:"
    start = next((i for i, line in enumerate(lines) if line.strip() == marker), None)
    if start is None:
        raise MergeError(f"{path.name} has no '{marker}' line")

    prelude = [line.rstrip() for line in lines[:start]
               if line.strip() and not line.strip().startswith("#")]

    entries: list[Entry] = []
    current: Entry | None = None
    for line in lines[start + 1:]:
        stripped = line.strip()
        if stripped.startswith("#"):
            continue  # every comment is dropped, including commented-out entries
        if not stripped:
            if current is not None:
                current.lines.append("")
            continue
        match = ENTRY_RE.match(line)
        if match:
            current = Entry(key=match.group("key"), name=(match.group("name") or "").strip(),
                            source=path)
            entries.append(current)
            continue
        if current is None:
            raise MergeError(f"{path.name}: content before the first entry")
        current.lines.append(line.rstrip())

    for entry in entries:
        while entry.lines and not entry.lines[-1]:
            entry.lines.pop()
    return entries, prelude


def read_library(folder: Path, source: Source) -> tuple[list[Entry], list[str], int, list[str]]:
    """Return every entry in a library folder, its shared prelude, file count and warnings."""
    files = sorted(p for p in folder.rglob("*.yml") if not p.name.lower().endswith(source.suffix))
    entries: list[Entry] = []
    warnings: list[str] = []
    preludes: dict[str, list[str]] = {}
    for path in files:
        file_entries, prelude = read_file(path, source.map_key)
        if prelude:
            preludes.setdefault("\n".join(prelude), prelude)
        for entry in file_entries:
            if not entry.lines:
                warnings.append(f"{path.relative_to(BASE).as_posix()}: "
                                f"{entry.key} is empty once comments are dropped, skipped")
                continue
            entries.append(entry)
    if len(preludes) > 1:
        raise MergeError(f"files disagree on content before '{source.map_key}:'")
    shared_prelude = next(iter(preludes.values()), [])
    return entries, shared_prelude, len(files), warnings


# -- Rendering ----------------------------------------------------------------

def render(entries: list[Entry], source: Source, prelude: list[str] | None = None) -> str:
    """The merged file: one map named after the source, entries a blank line apart."""
    prefix = ""
    if prelude:
        prefix = "\n".join([*prelude, ""]) + "\n"
    return f"{prefix}{source.map_key}:\n\n" + "\n\n".join(e.text() for e in entries) + "\n"


def render_crlf(entries: list[Entry], source: Source, prelude: list[str] | None = None) -> bytes:
    """Merged file as bytes, CRLF, which is what the repository uses."""
    return render(entries, source, prelude).replace("\n", "\r\n").encode("utf-8")


def find_duplicates(entries: list[Entry]) -> dict[str, list[Entry]]:
    seen: dict[str, list[Entry]] = {}
    for entry in entries:
        seen.setdefault(entry.key, []).append(entry)
    return {key: group for key, group in seen.items() if len(group) > 1}


# -- Files --------------------------------------------------------------------

def diff_entries(old: list[Entry], new: list[Entry]) -> tuple[list[str], list[str], list[str]]:
    """Keys added, removed and changed, from the old to the new entries."""
    old_by_key = {e.key: e.text() for e in old}
    new_by_key = {e.key: e.text() for e in new}
    added = sorted(new_by_key.keys() - old_by_key.keys())
    removed = sorted(old_by_key.keys() - new_by_key.keys())
    changed = sorted(k for k in old_by_key.keys() & new_by_key.keys() if old_by_key[k] != new_by_key[k])
    return added, removed, changed


def describe(added: list[str], removed: list[str], changed: list[str]) -> str:
    return f"+{len(added)} -{len(removed)} ~{len(changed)}"


def merge_library(folder: Path, source: Source, check: bool, dry_run: bool) -> int:
    """Merge one library; returns 0 for success and no drift, 1 for drift, 2 for error."""
    name = folder.name
    if not folder.is_dir():
        print(f"{name}: no such folder ({folder.as_posix()})", file=sys.stderr)
        return 2

    try:
        entries, prelude, file_count, warnings = read_library(folder, source)
    except MergeError as error:
        print(f"{name}: {error}", file=sys.stderr)
        return 2

    for warning in warnings:
        print(f"{name}: warning: {warning}", file=sys.stderr)

    output = source.root / f"{name}{source.suffix}"
    relative = output.relative_to(BASE).as_posix()

    if not entries:
        if not output.is_file():
            print(f"{name}: no entries to merge, nothing written")
            return 0
        # A library that lost every source file must lose its merge too.
        if check:
            print(f"{name}: {relative} is out of date (no source entries, should be removed)")
            return 1
        if dry_run:
            print(f"{name}: no source entries, would remove {relative}")
            return 0
        output.unlink()
        print(f"{name}: no source entries, removed {relative}")
        return 0

    duplicates = find_duplicates(entries)
    if duplicates:
        print(f"{name}: {len(duplicates)} duplicate key(s), nothing written:", file=sys.stderr)
        for key, group in sorted(duplicates.items()):
            sources = ", ".join(e.source.name for e in group if e.source)
            title = group[0].name or unquote_key(key)
            print(f"  {key} ({title}): {sources}", file=sys.stderr)
        return 2

    entries.sort(key=lambda e: e.sort_key)
    payload = render_crlf(entries, source, prelude)
    existing = output.read_bytes() if output.is_file() else None

    if existing == payload:
        print(f"{name}: {len(entries)} entry(s) from {file_count} file(s), "
              f"{relative} is in sync")
        return 0

    old_entries: list[Entry] = []
    if existing is not None:
        try:
            old_entries, _ = read_file(output, source.map_key)
        except MergeError:
            pass
    added, removed, changed = diff_entries(old_entries, entries)
    if existing is None:
        state = "missing"
    elif added or removed or changed:
        state = describe(added, removed, changed)
    else:
        state = "layout changed"

    if check:
        print(f"{name}: {len(entries)} entry(s) from {file_count} file(s), "
              f"{relative} is out of date ({state})")
        return 1

    if dry_run:
        print(f"{name}: {len(entries)} entry(s) from {file_count} file(s), "
              f"would write {relative} ({state})")
        return 0

    output.write_bytes(payload)
    print(f"{name}: {len(entries)} entry(s) from {file_count} file(s), "
          f"wrote {relative} ({state})")
    return 0


# -- Main ---------------------------------------------------------------------

def library_names(source: Source) -> list[str]:
    return sorted(p.name for p in source.root.iterdir() if p.is_dir())


def resolve_targets(
    tokens: list[str], available: dict[str, list[str]]
) -> tuple[list[tuple[Source, str]], list[str]]:
    """Turn CLI targets into (source, library) pairs, plus any unknown targets."""
    if not tokens:
        return [(source, name) for source in SOURCES for name in available[source.label]], []

    targets: list[tuple[Source, str]] = []
    unknown: list[str] = []
    seen: set[tuple[str, str]] = set()

    def add(source: Source, name: str) -> None:
        key = (source.label, name)
        if key not in seen:
            seen.add(key)
            targets.append((source, name))

    by_label = {source.label: source for source in SOURCES}
    for token in tokens:
        normalized = token.replace("\\", "/").strip("/")
        if not normalized:
            continue
        if "/" in normalized:
            scope, _, library = normalized.partition("/")
            source = by_label.get(scope)
            if source is None:
                unknown.append(token)
                continue
            if library in ("", "*"):
                for name in available[scope]:
                    add(source, name)
            elif library in available[scope]:
                add(source, library)
            else:
                unknown.append(token)
            continue
        if normalized in by_label and normalized not in available[normalized]:
            for name in available[normalized]:
                add(by_label[normalized], name)
            continue
        matches = [source for source in SOURCES if normalized in available[source.label]]
        if not matches:
            unknown.append(token)
            continue
        for source in matches:
            add(source, normalized)

    return targets, unknown


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Merge each library's per-file metadata or collection YAML files into one file.")
    parser.add_argument("libraries", nargs="*",
                        help="library folders under data/metadata or data/collections "
                             "(optionally metadata/<library> or collections/<library>); "
                             "default: all of them")
    parser.add_argument("-n", "--dry-run", action="store_true",
                        help="report what would change without writing")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 if a merged file is missing or out of date")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # avoid crashes on Windows consoles
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")

    for source in SOURCES:
        if not source.root.is_dir():
            print(f"Error: {source.root.as_posix()} is not a folder", file=sys.stderr)
            return 2

    available = {source.label: library_names(source) for source in SOURCES}
    targets, unknown = resolve_targets(args.libraries, available)
    if unknown:
        print(f"Error: no such library folder(s): {', '.join(unknown)}", file=sys.stderr)
        for source in SOURCES:
            print(f"Available {source.label}: {', '.join(available[source.label])}", file=sys.stderr)
        return 2

    status = 0
    for source, name in targets:
        code = merge_library(source.root / name, source, args.check, args.dry_run)
        if code == 2:
            return 2
        status = max(status, code)
    return status


if __name__ == "__main__":
    sys.exit(main())
