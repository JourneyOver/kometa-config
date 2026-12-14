#!/usr/bin/env python3
"""
merge_metadata.py

Flatten each library's per-title metadata files into one YAML file.

Every folder under ``data/metadata`` is one library's source tree: one YAML file
per title, each holding a single ``metadata:`` map. Kometa reads one file just
as happily as it reads a folder, so this script writes each library's entries to
``data/metadata/<library>-metadata.yml`` and leaves the source files untouched.

What is kept and what is dropped:

* Only the ``metadata:`` map is read, so the "# Posters from:" set link, TODOs
  and every other comment are not carried over.
* The title comment on the ID line (``  348: # Alien (1979)``) is kept, because
  it is what makes the merged file readable.
* Commented-out content (a ``#      0:`` season, a whole commented title) goes
  with the other comments.
* Entries are sorted by that title comment, with accents and punctuation folded
  away, so the merged file reads like a catalogue and a re-run always produces
  the same bytes.

A duplicate ID inside one library is refused: YAML would keep the last entry and
silently lose the other title.

Usage::

    python scripts/merge_metadata.py                # every library
    python scripts/merge_metadata.py movies         # one library
    python scripts/merge_metadata.py --dry-run      # show what would change
    python scripts/merge_metadata.py --check        # exit 1 if out of date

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
METADATA_ROOT = BASE / "data" / "metadata"
SUFFIX = "-metadata.yml"

# The opening line of an entry: two spaces, an ID, then an optional title
# comment, e.g. '  348: # Alien (1979)'.
ENTRY_RE = re.compile(r"^  ([^\s:#][^:]*?):(?:\s*#\s*(.*))?$")


def title_key(text: str) -> str:
    """Fold a title down to what it sorts by: no accents, no punctuation.

    Without this, 'Alien: Covenant' sorts before 'Alien Resurrection' and a
    superscript in 'Alien³' sorts after every 'Aliens'.
    """
    folded = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    folded = re.sub(r"[\W_]+", " ", folded.casefold()).strip()
    return folded or text.casefold()


# -- Data ---------------------------------------------------------------------

@dataclass
class Entry:
    """One title: its ID line and the body lines under it."""

    key: str
    name: str
    lines: list[str] = field(default_factory=list)
    source: Path | None = None

    @property
    def sort_key(self) -> tuple[str, str]:
        title = title_key(self.name) if self.name else ""
        return (title or title_key(self.key), title_key(self.key))

    def text(self) -> str:
        head = f"  {self.key}:"
        if self.name:
            head = f"{head} # {self.name}"
        return "\n".join([head, *self.lines])


class MergeError(Exception):
    """A source file cannot be merged."""


# -- Reading ------------------------------------------------------------------

def read_entries(path: Path) -> list[Entry]:
    """Return the entries of one metadata file, comments removed."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as error:
        raise MergeError(f"cannot read {path.name}: {error.strerror}") from error

    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == "metadata:"), None)
    if start is None:
        raise MergeError(f"{path.name} has no 'metadata:' line")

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
            current = Entry(key=match.group(1), name=(match.group(2) or "").strip(), source=path)
            entries.append(current)
            continue
        if current is None:
            raise MergeError(f"{path.name}: content before the first ID line")
        current.lines.append(line.rstrip())

    for entry in entries:
        while entry.lines and not entry.lines[-1]:
            entry.lines.pop()
    return entries


def read_library(folder: Path) -> tuple[list[Entry], int, list[str]]:
    """Return every entry in a library folder, the file count, and warnings."""
    files = sorted(p for p in folder.rglob("*.yml") if not p.name.lower().endswith(SUFFIX))
    entries: list[Entry] = []
    warnings: list[str] = []
    for path in files:
        for entry in read_entries(path):
            if not entry.lines:
                warnings.append(f"{path.relative_to(BASE).as_posix()}: "
                                f"{entry.key} is empty once comments are dropped, skipped")
                continue
            entries.append(entry)
    return entries, len(files), warnings


# -- Rendering ----------------------------------------------------------------

def render(entries: list[Entry]) -> str:
    """The merged file: one 'metadata:' map, entries a blank line apart."""
    return "metadata:\n\n" + "\n\n".join(e.text() for e in entries) + "\n"


def render_crlf(entries: list[Entry]) -> bytes:
    """Merged file as bytes, CRLF, which is what the repository uses."""
    return render(entries).replace("\n", "\r\n").encode("utf-8")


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


def merge_library(folder: Path, check: bool, dry_run: bool) -> int:
    """Merge one library; returns 0 for success and no drift, 1 for drift, 2 for error."""
    name = folder.name
    if not folder.is_dir():
        print(f"{name}: no such folder ({folder.as_posix()})", file=sys.stderr)
        return 2

    try:
        entries, file_count, warnings = read_library(folder)
    except MergeError as error:
        print(f"{name}: {error}", file=sys.stderr)
        return 2

    for warning in warnings:
        print(f"{name}: warning: {warning}", file=sys.stderr)

    output = METADATA_ROOT / f"{name}{SUFFIX}"
    relative = output.relative_to(BASE).as_posix()

    if not entries:
        if not output.is_file():
            print(f"{name}: no titles to merge, nothing written")
            return 0
        # A library that lost every source file must lose its merge too.
        if check:
            print(f"{name}: {relative} is out of date (no source titles, should be removed)")
            return 1
        if dry_run:
            print(f"{name}: no source titles, would remove {relative}")
            return 0
        output.unlink()
        print(f"{name}: no source titles, removed {relative}")
        return 0

    duplicates = find_duplicates(entries)
    if duplicates:
        print(f"{name}: {len(duplicates)} duplicate ID(s), nothing written:", file=sys.stderr)
        for key, group in sorted(duplicates.items()):
            sources = ", ".join(e.source.name for e in group if e.source)
            title = group[0].name or key
            print(f"  {key} ({title}): {sources}", file=sys.stderr)
        return 2

    entries.sort(key=lambda e: e.sort_key)
    payload = render_crlf(entries)
    existing = output.read_bytes() if output.is_file() else None

    if existing == payload:
        print(f"{name}: {len(entries)} title(s) from {file_count} file(s), "
              f"{relative} is in sync")
        return 0

    old_entries: list[Entry] = []
    if existing is not None:
        try:
            old_entries = read_entries(output)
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
        print(f"{name}: {len(entries)} title(s) from {file_count} file(s), "
              f"{relative} is out of date ({state})")
        return 1

    if dry_run:
        print(f"{name}: {len(entries)} title(s) from {file_count} file(s), "
              f"would write {relative} ({state})")
        return 0

    output.write_bytes(payload)
    print(f"{name}: {len(entries)} title(s) from {file_count} file(s), "
          f"wrote {relative} ({state})")
    return 0


# -- Main ---------------------------------------------------------------------

def library_names() -> list[str]:
    return sorted(p.name for p in METADATA_ROOT.iterdir() if p.is_dir())


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Merge each library's per-title metadata files into one YAML file.")
    parser.add_argument("libraries", nargs="*",
                        help="library folders under data/metadata (default: all of them)")
    parser.add_argument("-n", "--dry-run", action="store_true",
                        help="report what would change without writing")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 if a merged file is missing or out of date")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # avoid crashes on Windows consoles
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")

    if not METADATA_ROOT.is_dir():
        print(f"Error: {METADATA_ROOT.as_posix()} is not a folder", file=sys.stderr)
        return 2

    available = library_names()
    names = args.libraries or available
    unknown = [name for name in names if name not in available]
    if unknown:
        print(f"Error: no such library folder(s): {', '.join(unknown)}", file=sys.stderr)
        print(f"Available: {', '.join(available)}", file=sys.stderr)
        return 2

    status = 0
    for name in names:
        code = merge_library(METADATA_ROOT / name, args.check, args.dry_run)
        if code == 2:
            return 2
        status = max(status, code)
    return status


if __name__ == "__main__":
    sys.exit(main())
