"""Command line for mediux_to_kometa.py."""

from __future__ import annotations

import re
import sys
import textwrap

from ..cli import Target, build_parser as base_parser, run_targets, split_url
from ..console import info
from ..errors import UserError
from ..model import ArtOptions
from ..writer import Artifact, artifact_for
from . import __version__
from .build import build_entries, describe, load_title, no_artwork_error
from .client import MediuxClient
from .models import SITE_BASE

SET_HOSTS = {"mediux.io", "www.mediux.io", "mediux.pro", "www.mediux.pro"}
RE_SET_PATH = re.compile(r"/sets/(\d+)")
RE_DIGITS = re.compile(r"\d+")

EPILOG = textwrap.dedent(
    """\
    Examples:
      %(prog)s https://mediux.io/sets/13032
      %(prog)s https://mediux.pro/sets/13032
      %(prog)s 13032 --backdrops --logos
      %(prog)s 45123 --titlecards
      %(prog)s https://mediux.io/sets/46522 --dry-run

    Metadata files are written under data/metadata/movies/ and
    data/metadata/shows/; --anime switches those to anime-movies/ and
    anime/. Collection files are never written: a collection set
    produces one metadata file per member movie.
    """
)


def parse_target(value: str) -> Target:
    """Accept a Mediux set URL or a bare set ID."""
    value = value.strip()
    if not value:
        raise UserError("Empty set URL.")
    if RE_DIGITS.fullmatch(value):
        return Target(value, f"{SITE_BASE}/sets/{value}")

    host, path = split_url(value)

    # mediux.pro links still arrive from old notes and files; the ID is the same,
    # and everything this script emits points at mediux.io.
    if host in SET_HOSTS:
        match = RE_SET_PATH.fullmatch(path)
        if match:
            return Target(match.group(1), f"{SITE_BASE}/sets/{match.group(1)}")
        raise UserError(f"Not a Mediux set URL: {value}\nExpected https://mediux.io/sets/XXXXX")

    if "theposterdb.com" in host:
        raise UserError("TPDb sets are not handled by this script; it reads Mediux sets only.")

    raise UserError(
        f"Unsupported URL: {value}\nUse a Mediux set URL such as https://mediux.io/sets/13032"
    )


def build_parser():
    parser = base_parser(
        description="Write Kometa metadata YAML for a Mediux set into data/metadata/.",
        epilog=EPILOG,
        urls_metavar="URL",
        urls_help="Mediux set URL or set ID (repeatable)",
        version=__version__,
    )
    parser.add_argument("--backdrops", action="store_true", help="Also include url_background")
    parser.add_argument("--logos", action="store_true", help="Also include url_logo")
    parser.add_argument(
        "--titlecards",
        action="store_true",
        help="Include episode titlecards under each season",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    options = ArtOptions(backdrops=args.backdrops, logos=args.logos, titlecards=args.titlecards)
    client = MediuxClient(use_cache=not args.no_cache, max_wait=args.max_wait, verbose=args.verbose)

    def process(target: Target) -> list[Artifact]:
        ref = client.fetch_set(target.set_id)
        title = load_title(client, ref, options)
        entries = build_entries(ref, title, target, options)
        if not entries:
            raise no_artwork_error(ref, target)
        describe(target, ref, title, options)
        if ref.kind == "collection":
            info("  Collection file: skipped; writing each member movie separately.")
        return [artifact_for(entry, options, anime=args.anime) for entry in entries]

    return run_targets(args, parse_target=parse_target, process=process)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
