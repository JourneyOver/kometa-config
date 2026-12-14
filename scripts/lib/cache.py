"""A small JSON file cache with per-key-prefix TTLs and optional ETags."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping


class JsonCache:
    """Entries expire after a TTL chosen by key prefix; None means never.

    Entries that are revalidated with an ETag (the Mediux API) use no TTL.
    """

    VERSION = 4

    def __init__(
        self,
        directory: Path,
        *,
        enabled: bool = True,
        ttls: Mapping[str, int] | None = None,
        default_ttl: int | None = None,
    ) -> None:
        self.directory = directory
        self.enabled = enabled
        self._ttls = tuple((ttls or {}).items())
        self._default_ttl = default_ttl

    def ttl_for(self, key: str) -> int | None:
        for prefix, ttl in self._ttls:
            if key.startswith(prefix):
                return ttl
        return self._default_ttl

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return self.directory / f"{digest}.json"

    def _load(self, path: Path) -> dict | None:
        try:
            payload = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict) or payload.get("version") != self.VERSION:
            return None
        return payload

    def _expired(self, payload: dict) -> bool:
        ttl = self.ttl_for(str(payload.get("key") or ""))
        if ttl is None:
            return False
        try:
            fetched = datetime.fromisoformat(str(payload["fetchedAt"]))
        except (KeyError, ValueError):
            return True
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - fetched > timedelta(seconds=ttl)

    def entry(self, key: str) -> dict | None:
        """The whole cache entry (data, etag, fetchedAt), or None."""
        if not self.enabled:
            return None
        payload = self._load(self._path(key))
        if payload is None or payload.get("key") != key or "data" not in payload:
            return None
        return None if self._expired(payload) else payload

    def get(self, key: str) -> object | None:
        payload = self.entry(key)
        return payload["data"] if payload is not None else None

    def set(self, key: str, data: object, *, etag: str | None = None) -> None:
        if not self.enabled:
            return
        payload = {
            "version": self.VERSION,
            "key": key,
            "fetchedAt": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }
        if etag:
            payload["etag"] = etag
        path = self._path(key)
        temp = path.with_suffix(".tmp")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
            os.replace(temp, path)
        except OSError:
            temp.unlink(missing_ok=True)

    def prune(self) -> int:
        """Delete cache files that are past their TTL, unreadable or from an old version."""
        if not self.enabled:
            return 0
        try:
            paths = list(self.directory.glob("*.json"))
        except OSError:
            return 0
        removed = 0
        for path in paths:
            payload = self._load(path)
            if payload is not None and not self._expired(payload):
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed
