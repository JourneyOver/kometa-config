"""Where metadata is written and where caches live."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def default_metadata_dir() -> Path:
    """The config's data/metadata folder, beside the scripts/ folder."""
    # <config>/scripts/lib/paths.py -> parents[2] is <config>
    return Path(__file__).resolve().parents[2] / "data" / "metadata"


def user_cache_dir(env_var: str, folder: str) -> Path:
    """The user cache directory for one script, honouring an env override."""
    override = os.environ.get(env_var)
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / folder
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / folder
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".cache") / folder


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)
