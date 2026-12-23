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
                 TMDb ID (or its IMDb ID when Mediux has no TMDb ID).
    Collections  no collection file. Every member movie with artwork gets its
                 own metadata file in data/metadata/movies, so a collection set
                 is never grouped into a single "Movies" file.

Pass --anime to send shows to data/metadata/anime and movies (including the
member movies of a collection) to data/metadata/anime-movies instead.

Files are named "<Title> (<Year>) {<provider>-<id>}.yml", where the provider is
the one whose ID Kometa matches on: tmdb for movies, tvdb for shows (imdb when
the preferred ID is absent). When no provider ID is available the Mediux ID is
used with the provider "mediux". For example a set with two Godzilla movies
writes "Godzilla Minus One (2023) {tmdb-940721}.yml" and
"Godzilla Minus Zero (2026) {tmdb-1381071}.yml".

A title whose provider ID was resolved on an earlier run under another provider
(for example an IMDb-keyed file from before Mediux supplied its TVDb ID) has that
old generated file removed when the new file is written, so one title does not
end up with two metadata files. Pass --dry-run to see which files would go.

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

The implementation lives in lib/mediux/; this file is only the entry point.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.mediux.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
