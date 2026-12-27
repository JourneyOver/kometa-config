"""Output helpers. Progress goes to stderr; stdout is left unused."""

from __future__ import annotations

import sys


def info(message: str = "") -> None:
    sys.stdout.flush()
    print(message, file=sys.stderr)


def warn(message: str) -> None:
    print(f"[warning] {message}", file=sys.stderr)


def error(message: str) -> None:
    print(f"[error] {message}", file=sys.stderr)
