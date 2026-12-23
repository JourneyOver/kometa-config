"""Command line for tpdb_to_kometa.py."""

from __future__ import annotations

import sys
import textwrap

from ..cli import Target, build_parser as base_parser, run_targets
from ..mediux.client import MediuxClient
from ..model import ArtOptions
from ..writer import Artifact, artifact_for
from . import __version__
from .build import describe, process_set
from .client import DEFAULT_DELAY, TpdbClient
from .scrape import parse_target

EPILOG = textwrap.dedent(
    """\
    Examples:
      %(prog)s https://theposterdb.com/set/11318
      %(prog)s 11318 --additional-content
      %(prog)s https://theposterdb.com/set/11318 --dry-run
      %(prog)s 11318 --additional-content --anime

    The primary poster grid is always read. --additional-content also
    reads every "Additional Set" linked from the page. Collection cards
    are skipped; only movie and show metadata files are written.
    """
)


def build_parser():
    parser = base_parser(
        description="Write Kometa metadata YAML for a ThePosterDB set into data/metadata/.",
        epilog=EPILOG,
        urls_metavar="SET",
        urls_help="TPDb set URL or set ID (repeatable)",
        version=__version__,
    )
    parser.add_argument(
        "--additional-content",
        action="store_true",
        help='Also read the page\'s "Additional Set" links',
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        metavar="SECONDS",
        help=f"Delay between requests (default: {DEFAULT_DELAY})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    use_cache = not args.no_cache

    client = TpdbClient(
        mediux=MediuxClient(use_cache=use_cache, max_wait=args.max_wait, verbose=args.verbose),
        delay=args.delay,
        max_wait=args.max_wait,
        use_cache=use_cache,
        verbose=args.verbose,
    )
    pruned = client.cache.prune()
    if pruned and args.verbose:
        print(f"[tpdb] pruned {pruned} stale cache file(s)", file=sys.stderr)

    options = ArtOptions()  # TPDb sets carry posters only

    def process(target: Target) -> list[Artifact]:
        page, result = process_set(client, target, include_additional=args.additional_content)
        describe(page, result)
        return [artifact_for(entry, options, anime=args.anime) for entry in result.entries]

    return run_targets(args, parse_target=parse_target, process=process)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
