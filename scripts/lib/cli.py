"""Argument parsing and the per-set run loop shared by both scripts."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .console import error, info
from .errors import SourceError, UserError
from .http import MAX_RETRY_WAIT
from .paths import default_metadata_dir
from .writer import Artifact, write_metadata_artifacts


@dataclass(frozen=True)
class Target:
    """A set the user asked for: its ID on the source and its canonical URL."""

    set_id: str
    url: str


def split_url(value: str) -> tuple[str, str]:
    """(lower-cased host, path without a trailing slash) of a URL or bare host/path."""
    parsed = urlparse(value if "://" in value else f"https://{value}")
    return (parsed.hostname or "").lower(), parsed.path.rstrip("/")


def build_parser(
    *,
    description: str,
    epilog: str,
    urls_metavar: str,
    urls_help: str,
    version: str,
) -> argparse.ArgumentParser:
    """A parser with the options every script has; callers add their own."""
    parser = argparse.ArgumentParser(
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=epilog,
    )
    parser.add_argument("urls", nargs="+", metavar=urls_metavar, help=urls_help)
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
    parser.add_argument(
        "--no-cache", action="store_true", help="Do not read or write the response cache"
    )
    parser.add_argument(
        "--max-wait",
        type=int,
        default=MAX_RETRY_WAIT,
        metavar="SECONDS",
        help=f"Longest Retry-After to wait out (default: {MAX_RETRY_WAIT})",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Log requests to stderr")
    parser.add_argument("--version", action="version", version=f"%(prog)s {version}")
    return parser


def run_targets(
    args: argparse.Namespace,
    *,
    parse_target: Callable[[str], Target],
    process: Callable[[Target], list[Artifact]],
) -> int:
    """Parse every URL, build each set's artifacts and write them.

    `process` reads one set, prints its own summary and returns the artifacts
    to write. A UserError or SourceError fails that set and the run moves on.
    Returns the process exit code.
    """
    try:
        targets = [parse_target(url) for url in args.urls]
    except UserError as exc:
        error(str(exc))
        return 1

    failures = 0
    used: set[tuple[str, str]] = set()
    for index, target in enumerate(targets, start=1):
        if len(targets) > 1:
            info(f"[{index}/{len(targets)}] {target.url}")
        try:
            artifacts = process(target)
        except (UserError, SourceError) as exc:
            error(str(exc))
            failures += 1
            continue
        write_metadata_artifacts(
            artifacts, metadata_dir=args.metadata_dir, dry_run=args.dry_run, used=used
        )
    return 1 if failures else 0
