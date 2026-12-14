"""Exception types shared by every script and source."""

from __future__ import annotations

MISSING_CODES = frozenset({"resource.notFound", "resource.gone"})
MISSING_STATUSES = frozenset({404, 410})


class UserError(RuntimeError):
    """A problem the user can fix (bad URL, unsupported set, no usable artwork)."""


class NoArtworkError(UserError):
    """The source set holds no artwork this run would write."""


class SourceError(RuntimeError):
    """A request to a remote source failed."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.request_id = request_id

    @property
    def is_missing(self) -> bool:
        return self.code in MISSING_CODES or self.status in MISSING_STATUSES
