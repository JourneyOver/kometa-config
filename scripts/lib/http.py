"""One requests wrapper for every remote service the scripts talk to."""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

try:
    import requests
except ImportError:  # pragma: no cover - dependency error path
    sys.exit("Error: the 'requests' library is required. Install it with: pip install requests")

from .errors import SourceError

RETRYABLE_STATUSES = {429, 503}
RATE_LIMIT_CODES = {429: "request.rateLimited", 503: "service.unavailable"}

REQUEST_TIMEOUT = 30
MAX_RETRY_WAIT = 60
MAX_ATTEMPTS = 3


def parse_retry_after(value: str | None) -> int | None:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP date)."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return int(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, int((when - datetime.now(timezone.utc)).total_seconds()))


class HttpClient:
    """Session with timeouts, Retry-After handling and an optional delay."""

    def __init__(
        self,
        *,
        user_agent: str,
        accept: str = "*/*",
        extra_headers: dict[str, str] | None = None,
        timeout: int = REQUEST_TIMEOUT,
        delay: float = 0.0,
        max_wait: int = MAX_RETRY_WAIT,
        max_attempts: int = MAX_ATTEMPTS,
        verbose: bool = False,
        log_prefix: str = "http",
    ) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": user_agent, "Accept": accept, **(extra_headers or {})}
        )
        self.timeout = timeout
        self.delay = max(0.0, delay)
        self.max_wait = max_wait
        self.max_attempts = max_attempts
        self.verbose = verbose
        self.log_prefix = log_prefix

    def _log(self, message: str) -> None:
        if self.verbose:
            print(f"[{self.log_prefix}] {message}", file=sys.stderr)

    def get(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        allow_statuses: tuple[int, ...] = (),
        raise_for_status: bool = True,
    ) -> requests.Response:
        """GET `url`, retrying 429/503 answers that ask for a short wait.

        With raise_for_status=False the caller inspects any response itself
        (rate-limit exhaustion still raises).
        """
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = self.session.get(
                    url, params=params, headers=headers, timeout=self.timeout
                )
            except requests.Timeout:
                raise SourceError(f"Request timed out after {self.timeout}s: {url}") from None
            except requests.RequestException as exc:
                raise SourceError(f"Could not reach {url}: {exc}") from exc

            status = response.status_code
            self._log(f"GET {response.url} -> {status}")

            if status in RETRYABLE_STATUSES:
                wait = parse_retry_after(response.headers.get("Retry-After"))
                if wait is None or wait > self.max_wait or attempt == self.max_attempts:
                    hint = (
                        f"Retry-After was {wait}s."
                        if wait is not None
                        else "No Retry-After header was returned."
                    )
                    raise SourceError(
                        f"Rate limited or unavailable ({status}): {url}. {hint} Try again later.",
                        status=status,
                        code=RATE_LIMIT_CODES[status],
                    )
                self._log(f"waiting {wait}s as requested")
                time.sleep(wait)
                continue

            if self.delay:
                time.sleep(self.delay)

            if raise_for_status and status >= 400 and status not in allow_statuses:
                raise SourceError(f"Request failed ({status}): {response.url}", status=status)
            return response

        raise SourceError(f"Could not fetch {url}")  # pragma: no cover - loop returns or raises
