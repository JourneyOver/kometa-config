"""Filenames for generated metadata files."""

from __future__ import annotations

import os
import re

RESERVED_FILENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{n}" for n in range(1, 10)),
    *(f"LPT{n}" for n in range(1, 10)),
}

RE_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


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
