"""TitleEntry -> Kometa metadata YAML."""

from __future__ import annotations

import json
import re

from .model import ArtOptions, SeasonArt, TitleEntry


def comment(value: object) -> str:
    """Collapse whitespace for a single-line YAML comment."""
    return re.sub(r"\s+", " ", str(value)).strip()


def quoted(value: str) -> str:
    """Quote a string as a YAML double-quoted scalar (JSON escaping)."""
    return json.dumps(value, ensure_ascii=False)


def _asset(key: str, url: str | None, depth: int) -> list[str]:
    return [f"{' ' * depth}{key}: {quoted(url)}"] if url else []


def _season_lines(entry: TitleEntry, options: ArtOptions) -> list[str]:
    chosen: list[tuple[SeasonArt, tuple]] = []
    for season in entry.seasons:
        episodes = season.episodes if options.titlecards else ()
        if season.poster or episodes:
            chosen.append((season, episodes))
    if not chosen:
        return []

    lines = ["    seasons:"]
    for season, episodes in chosen:
        lines.append(f"      {season.number}:")
        lines += _asset("url_poster", season.poster, 8)
        if episodes:
            lines.append("        episodes:")
            for episode in episodes:
                lines.append(f"          {episode.number}:")
                lines += _asset("url_poster", episode.titlecard, 12)
    return lines


def render_entry(entry: TitleEntry, options: ArtOptions = ArtOptions()) -> str:
    lines = ["# Posters from:", f"# {entry.source_url}"]
    lines += [f"# WARNING: {comment(warning)}" for warning in entry.warnings]
    lines += ["", "metadata:", "", f"  {entry.key}: # {comment(entry.label)}"]
    lines += _asset("url_poster", entry.poster, 4)
    if options.backdrops:
        lines += _asset("url_background", entry.backdrop, 4)
    if options.logos:
        lines += _asset("url_logo", entry.logo, 4)
    lines += _season_lines(entry, options)
    return "\n".join(lines).rstrip() + "\n"
