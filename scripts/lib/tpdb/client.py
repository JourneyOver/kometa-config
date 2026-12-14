"""Everything the TPDb flow talks to, bundled so functions take one argument."""

from __future__ import annotations

from pathlib import Path

from ..cache import JsonCache
from ..errors import SourceError
from ..http import MAX_RETRY_WAIT, HttpClient
from ..mediux.client import MediuxClient
from ..paths import user_cache_dir
from . import __version__

SITE_BASE = "https://theposterdb.com"
TMDB_BASE = "https://www.themoviedb.org"
TVMAZE_BASE = "https://api.tvmaze.com"
IMDB_SUGGEST = "https://v3.sg.media-imdb.com/suggestion/x"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 kometa-tpdb-to-yaml/{__version__}"
)
ACCEPT = "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"

DEFAULT_DELAY = 0.75

SET_CACHE_TTL = 12 * 60 * 60
TITLE_CACHE_TTL = 7 * 24 * 60 * 60
EXTERNAL_CACHE_TTL = 7 * 24 * 60 * 60


def default_cache_dir() -> Path:
    return user_cache_dir("TPDB_CACHE_DIR", "tpdb-scrape-cache")


def ensure_page(html: str, url: str) -> None:
    if "Just a moment..." in html and "cf-chl" in html:
        raise SourceError(
            f"TPDb returned a Cloudflare challenge for {url}. "
            "Try again later, or open the set in a browser and retry."
        )


class TpdbClient:
    """HTTP (with a polite delay), the page cache and the Mediux ID lookup."""

    def __init__(
        self,
        *,
        mediux: MediuxClient,
        delay: float = DEFAULT_DELAY,
        max_wait: int = MAX_RETRY_WAIT,
        use_cache: bool = True,
        verbose: bool = False,
        cache_dir: Path | None = None,
    ) -> None:
        self.http = HttpClient(
            user_agent=USER_AGENT,
            accept=ACCEPT,
            extra_headers={"Accept-Language": "en-US,en;q=0.9"},
            delay=delay,
            max_wait=max_wait,
            verbose=verbose,
            log_prefix="tpdb",
        )
        self.cache = JsonCache(
            cache_dir or default_cache_dir(),
            enabled=use_cache,
            ttls={"set:": SET_CACHE_TTL, "title:": TITLE_CACHE_TTL},
            default_ttl=EXTERNAL_CACHE_TTL,
        )
        self.mediux = mediux

    def fetch_page(self, url: str) -> str:
        """GET an HTML page, failing clearly on a Cloudflare challenge."""
        html = self.http.get(url).text
        ensure_page(html, url)
        return html
