#!/usr/bin/env python3
"""
tpdb_to_kometa.py

Turn a ThePosterDB (TPDb) set into Kometa metadata YAML files inside a Kometa
config.

TPDb has no public API, so this script reads the public set pages. The primary
poster grid is always read. With --additional-content, each "Additional Set"
linked from the page is read as well, so a page such as
https://theposterdb.com/set/11318 can include its related sets instead of only
the main "Marvel Television" grid.

Each poster card links to a TPDb title page, which carries the title's TMDb ID.
Movies are keyed by that TMDb ID. Shows are keyed by TVDb or IMDb, because Kometa
matches show metadata by those IDs. When TPDb or TMDb does not expose the ID
Kometa needs, the Mediux public API is asked for the title's provider IDs (it
mirrors TMDB's IDs and needs no key); failing that, an IMDb ID is resolved from
IMDb's title search and TVMaze.

Collection cards are not written as Kometa collection files. Collection artwork
is skipped, matching the current Mediux helper; only movie and show metadata
files are produced.

Output follows mediux_to_kometa.py:

    <Title> (<Year>) {<provider>-<id>}.yml

in data/metadata/movies/ and data/metadata/shows/ (or anime-movies/ and anime/
with --anime). Pass --dry-run to see the paths without writing anything.

A title whose provider ID was resolved on an earlier run under another provider
(for example an IMDb-keyed file from before Mediux supplied its TVDb ID) has that
old generated file removed when the new file is written, so one title does not
end up with two metadata files. Pass --dry-run to see which files would go.

Usage:
    python scripts/tpdb_to_kometa.py https://theposterdb.com/set/11318
    python scripts/tpdb_to_kometa.py 11318 --additional-content
    python scripts/tpdb_to_kometa.py https://theposterdb.com/set/11318 --dry-run
    python scripts/tpdb_to_kometa.py 11318 --additional-content --anime

Requires:
    pip install requests beautifulsoup4

ThePosterDB's terms do not permit automated scraping. Use this for your own
library, keep the request delay, and prefer a downloaded set where possible.
Responses are cached under the user cache directory; stale entries are pruned at
startup, and --no-cache disables the cache entirely.

The implementation lives in lib/tpdb/; this file is only the entry point.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.tpdb.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
