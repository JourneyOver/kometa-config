"""Read-only client for the Mediux public API, with an ETag-revalidated cache."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from ..cache import JsonCache
from ..errors import SourceError, UserError
from ..http import MAX_RETRY_WAIT, REQUEST_TIMEOUT, HttpClient
from ..ids import ProviderIds
from ..paths import user_cache_dir
from . import __version__
from .models import (
    KIND_SPECS,
    OTHER_SET_KINDS,
    SUPPORTED_SET_KINDS,
    SetRef,
    parse_external_ids,
)

API_BASE = "https://api.mediux.io"
USER_AGENT = f"kometa-mediux-to-yaml/{__version__}"


def default_cache_dir() -> Path:
    return user_cache_dir("MEDIUX_CACHE_DIR", "mediux-api-cache")


def _json_object(response) -> dict | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


class MediuxClient:
    def __init__(
        self,
        *,
        use_cache: bool = True,
        timeout: int = REQUEST_TIMEOUT,
        max_wait: int = MAX_RETRY_WAIT,
        verbose: bool = False,
        cache_dir: Path | None = None,
    ) -> None:
        self.http = HttpClient(
            user_agent=USER_AGENT,
            accept="application/json",
            timeout=timeout,
            max_wait=max_wait,
            verbose=verbose,
            log_prefix="mediux",
        )
        # No TTL: every entry is revalidated with its ETag, so an unchanged
        # response costs a 304 rather than a full body.
        self.cache = JsonCache(cache_dir or default_cache_dir(), enabled=use_cache)

    # -- transport ---------------------------------------------------------

    def get(self, path: str) -> object:
        """GET a public API path and return the response's `data` value."""
        url = f"{API_BASE}{path}"
        cached = self.cache.entry(url)
        headers = {"If-None-Match": cached["etag"]} if cached and cached.get("etag") else {}

        response = self.http.get(url, headers=headers, raise_for_status=False)
        if response.status_code == 304:
            if cached is not None:
                return cached["data"]
            response = self.http.get(url, raise_for_status=False)  # cache vanished

        payload = _json_object(response)
        if response.status_code == 200:
            if payload is None or "data" not in payload:
                raise SourceError("Mediux returned an unexpected response without a data envelope.")
            etag = response.headers.get("ETag")
            if etag:
                self.cache.set(url, payload["data"], etag=etag)
            return payload["data"]
        raise self._error(response, payload)

    def get_object(self, path: str) -> dict:
        data = self.get(path)
        if not isinstance(data, dict):
            raise SourceError(f"Mediux returned an unexpected response for {path}.")
        return data

    @staticmethod
    def _error(response, payload: dict | None) -> SourceError:
        error = (payload or {}).get("error") or {}
        code = error.get("code")
        message = error.get("message") or response.reason or f"HTTP {response.status_code}"
        request_id = error.get("requestId") or response.headers.get("cf-ray")
        detail = f"{code}: {message}" if code else f"HTTP {response.status_code}: {message}"
        if request_id:
            detail += f" (request {request_id})"
        return SourceError(detail, code=code, status=response.status_code, request_id=request_id)

    # -- endpoints ---------------------------------------------------------

    def fetch_set(self, set_id: str) -> SetRef:
        """Find which kind of set an ID is and return its API payload."""
        for kind, route in SUPPORTED_SET_KINDS:
            data = self._probe(f"/{route}/{set_id}", f"{kind}Set")
            if data is not None:
                return SetRef(kind, data)

        for kind, route in OTHER_SET_KINDS:
            if self._probe(f"/{route}/{set_id}", f"{kind}Set") is not None:
                raise UserError(
                    f"Mediux set {set_id} is a {kind} set, which has no Kometa equivalent.\n"
                    "This script handles show, movie and collection sets."
                )

        raise UserError(f"No Mediux set with ID {set_id} was found.")

    def _probe(self, path: str, expected_kind: str) -> dict | None:
        """The payload at `path` if it exists and is of `expected_kind`."""
        try:
            data = self.get(path)
        except SourceError as exc:
            if exc.is_missing:
                return None
            raise
        return data if isinstance(data, dict) and data.get("kind") == expected_kind else None

    def title_detail(self, kind: str, mediux_id: int) -> dict | None:
        """A title's detail record, or None when Mediux no longer has it."""
        family = KIND_SPECS[kind][0]
        try:
            return self.get_object(f"/{family}/{mediux_id}")
        except SourceError as exc:
            if exc.is_missing:
                return None
            raise

    def find_ids(
        self, kind: str, *, tmdb_id: str | None = None, imdb_id: str | None = None
    ) -> ProviderIds | None:
        """Resolve provider IDs from a TMDb or IMDb ID (show or movie).

        Mediux mirrors TMDB's IDs, including the TVDb ID Kometa needs for shows.
        It only lists titles that have published artwork, so "not found" means
        "not covered by Mediux", not "no such title".
        """
        family = KIND_SPECS[kind][0]
        for provider, key in (("tmdb", tmdb_id), ("imdb", imdb_id)):
            if not key:
                continue
            try:
                data = self.get(f"/{family}/{provider}/{quote(key)}")
            except SourceError as exc:
                if exc.is_missing or exc.status == 400:
                    continue
                raise
            ids = parse_external_ids(data)
            if ids.has_any:
                return ids
        return None
