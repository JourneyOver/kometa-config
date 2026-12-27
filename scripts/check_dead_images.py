#!/usr/bin/env python3
"""
check_dead_images.py

Checks every image link in the Kometa YAML files and reports the ones that are
dead or unreadable.

Scanned hosts:
  * https://img.mediux.io/assets/...
  * https://theposterdb.com/api/assets/...

Old Mediux API links (https://api.mediux.pro/assets/...) are ignored on purpose.
They are currently dead and will be migrated to img.mediux.io separately, so
they are counted but never checked.

Usage:
    python scripts/check_dead_images.py
    python scripts/check_dead_images.py data --workers 8
    python scripts/check_dead_images.py data --recheck
    python scripts/check_dead_images.py data --no-cache

Output:
    config/reports/custom/dead_images.txt -- summary plus every broken link
                                             with the file and line it appears on

Healthy links are cached in config/reports/custom/image_link_cache.json for a week
(see --max-age-days), so repeated runs only check new and previously broken
links. Dead links are never cached and are checked again every run.

Merged files written by scripts/merge_data.py (*-metadata.yml and
*-collection.yml) are skipped, since their links already appear in the
per-title source files.

ThePosterDB rate limits bursts, so requests to it are spaced out by one second
by default (--posterdb-delay). A full cold run therefore takes a while; later
runs reuse the cache and are much faster.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

# -- Paths --------------------------------------------------------------------

BASE = Path(__file__).resolve().parent.parent  # repo root
DEFAULT_FOLDER = BASE / "data"
DEFAULT_OUTPUT = BASE / "config" / "reports" / "custom" / "dead_images.txt"
DEFAULT_CACHE = BASE / "config" / "reports" / "custom" / "image_link_cache.json"

# -- Constants ----------------------------------------------------------------

YAML_EXTS = {".yml", ".yaml"}
# Merged output from scripts/merge_data.py; skip it so source links are not counted twice.
MERGE_SUFFIXES = ("-metadata.yml", "-collection.yml")
CACHE_VERSION = 1

USER_AGENT = "Mozilla/5.0 (compatible; kometa-image-check/1.0)"
RETRY_STATUSES = {429, 500, 502, 503, 504}
FALLBACK_STATUSES = {403, 405, 501}  # HEAD refused; try GET
RATE_LIMIT_WAIT = 60.0               # when a 429 has no Retry-After header
MAX_RETRY_WAIT = 600.0

MAX_REFS_PER_URL = 10                # report the first N occurrences, then a count

# Directories that never hold Kometa YAML and can be very large.
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__",
             ".ruff_cache", ".mypy_cache", ".pytest_cache"}

# Links the user asked to check.
LINK_RE = re.compile(
    r'https://(?:img\.mediux\.io/assets|theposterdb\.com/api/assets)'
    r'[^\s"\'#,\]\})]*'
)

# Old Mediux API links, counted but not checked.
IGNORED_RE = re.compile(
    r'https://api\.mediux\.pro/assets/[^\s"\'#,\]\})]*'
)

# -- Data model ---------------------------------------------------------------

@dataclass(frozen=True)
class Occurrence:
    url: str
    path: str
    line: int

    @property
    def ref(self) -> str:
        return f"{self.path}:{self.line}"

    @property
    def host(self) -> str:
        return urlparse(self.url).netloc


@dataclass
class Scan:
    occurrences: list[Occurrence] = field(default_factory=list)
    ignored: int = 0
    files: int = 0
    read_errors: list[str] = field(default_factory=list)

    @property
    def urls(self) -> dict[str, list[Occurrence]]:
        grouped: dict[str, list[Occurrence]] = {}
        for occurrence in self.occurrences:
            grouped.setdefault(occurrence.url, []).append(occurrence)
        return grouped


# -- Rate pacing --------------------------------------------------------------

class Pacer:
    """Space out requests per host so a host is not hit too quickly.

    The lock is held only while waiting and claiming the next slot. Requests
    themselves run outside the lock, so a zero interval still allows the
    thread pool to work in parallel.
    """

    def __init__(self, intervals: dict[str, float]) -> None:
        self._intervals = intervals
        self._next: dict[str, float] = {}
        self._lock = Lock()

    def wait(self, host: str) -> None:
        interval = self._intervals.get(host, 0.0)
        if interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            ready = self._next.get(host, now)
            if ready > now:
                time.sleep(ready - now)
                now = ready
            self._next[host] = now + interval


# -- Cache --------------------------------------------------------------------

def load_cache(path: Path) -> dict[str, str]:
    """Return {url: checked ISO timestamp} for previously healthy links."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(f"Warning: couldn't read cache {path}, starting fresh")
        return {}
    if payload.get("version") != CACHE_VERSION or not isinstance(payload.get("urls"), dict):
        print(f"Warning: ignoring cache {path} written by an older version")
        return {}
    return {url: checked for url, checked in payload["urls"].items()
            if isinstance(url, str) and isinstance(checked, str)}


def save_cache(path: Path, entries: dict[str, str]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(
            json.dumps({"version": CACHE_VERSION, "urls": entries},
                       indent=2, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(temp, path)
    except OSError as error:
        print(f"Warning: couldn't save cache {path}: {error}")


def is_fresh(checked: str, max_age_days: float) -> bool:
    if max_age_days <= 0:
        return True
    try:
        when = datetime.fromisoformat(checked)
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when < timedelta(days=max_age_days)


# -- Scanning -----------------------------------------------------------------

def find_yaml_files(folder: Path) -> list[Path]:
    files = []
    for path in folder.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in YAML_EXTS:
            continue
        if path.name.lower().endswith(MERGE_SUFFIXES):
            continue
        try:
            parents = path.relative_to(folder).parts[:-1]
        except ValueError:
            parents = path.parts
        if any(part in SKIP_DIRS for part in parents):
            continue
        files.append(path)
    return sorted(files, key=lambda p: str(p).lower())


def scan_folder(folder: Path) -> Scan:
    scan = Scan(files=0)
    for path in find_yaml_files(folder):
        scan.files += 1
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            scan.read_errors.append(f"{path}: {error}")
            continue
        rel = path.relative_to(folder).as_posix()
        for number, line in enumerate(text.splitlines(), start=1):
            for match in LINK_RE.finditer(line):
                scan.occurrences.append(Occurrence(match.group(0), rel, number))
            scan.ignored += len(IGNORED_RE.findall(line))
    return scan


# -- Link checking ------------------------------------------------------------

def retry_after(headers, default: float) -> float:
    value = headers.get("Retry-After") if headers else None
    if not value:
        return default
    value = value.strip()
    if value.isdigit():
        wait = float(value)
    else:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return default
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        wait = (when - datetime.now(timezone.utc)).total_seconds()
    return min(max(wait, 0.0), MAX_RETRY_WAIT)


def _fetch(url: str, method: str, timeout: float):
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "image/avif,image/webp,image/png,image/jpeg,*/*;q=0.8",
    }
    if method == "GET":
        headers["Range"] = "bytes=0-0"  # do not download the whole image
    request = Request(url, method=method, headers=headers)
    with urlopen(request, timeout=timeout) as response:
        return (response.status,
                response.headers.get("Content-Type") or "",
                response.headers.get("Content-Length") or "")


def _fetch_image(url: str, timeout: float):
    """HEAD the link, falling back to a one-byte GET when HEAD is refused."""
    try:
        return _fetch(url, "HEAD", timeout)
    except HTTPError as error:
        if error.code in FALLBACK_STATUSES:
            return _fetch(url, "GET", timeout)
        raise


def looks_like_error_page(content_type: str) -> bool:
    base = content_type.split(";")[0].strip().lower()
    return base.startswith("text/") or base in {"application/json", "application/xml"}


def probe(url: str, timeout: float, retries: int, pacer: Pacer) -> tuple[str, str | None]:
    """Return ("ok", None), ("dead", reason) or ("error", reason)."""
    host = urlparse(url).netloc
    last = "unknown error"
    backoff = 2.0

    for attempt in range(retries + 1):
        pacer.wait(host)
        try:
            _, content_type, content_length = _fetch_image(url, timeout)

            # Some hosts answer HEAD with a generic page; confirm with GET.
            if looks_like_error_page(content_type):
                pacer.wait(host)
                _, content_type, content_length = _fetch(url, "GET", timeout)
            if looks_like_error_page(content_type):
                return ("error", f"not an image ({content_type.split(';')[0]})")
            if content_length == "0":
                return ("error", "empty response")
            return ("ok", None)

        except HTTPError as error:
            if error.code in (404, 410):
                return ("dead", f"HTTP {error.code}")
            last = f"HTTP {error.code}"
            if error.code in RETRY_STATUSES and attempt < retries:
                wait = retry_after(
                    error.headers,
                    RATE_LIMIT_WAIT if error.code == 429 else backoff,
                )
                time.sleep(wait)
                backoff = min(backoff * 2, MAX_RETRY_WAIT)
                continue
            return ("error", last)

        except (URLError, OSError, ValueError) as error:
            last = f"network error: {getattr(error, 'reason', error)}"
            if attempt < retries:
                time.sleep(backoff)
                backoff = min(backoff * 2, MAX_RETRY_WAIT)
                continue
            return ("error", last)

    return ("error", last)


def check_links(urls: list[str],
                cached: dict[str, str],
                max_age_days: float,
                workers: int,
                timeout: float,
                retries: int,
                intervals: dict[str, float]):
    """Return ({url: (kind, reason)}, checked_ok, reused_from_cache)."""
    results: dict[str, tuple[str, str | None]] = {}
    checked_ok: dict[str, str] = {}
    reused: set[str] = set()
    now = datetime.now(timezone.utc)

    todo = []
    for url in urls:
        checked = cached.get(url)
        if checked and is_fresh(checked, max_age_days):
            results[url] = ("ok", None)
            reused.add(url)
        else:
            todo.append(url)

    if todo:
        print(f"Checking {len(todo)} link(s) on {len(set(map(host_of, todo)))} host(s)...")
        pacer = Pacer(intervals)
        tty = sys.stdout.isatty()
        done = 0
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {pool.submit(probe, url, timeout, retries, pacer): url
                       for url in todo}
            for future in as_completed(futures):
                url = futures[future]
                result = future.result()
                results[url] = result
                if result[0] == "ok":
                    checked_ok[url] = now.isoformat(timespec="seconds")
                done += 1
                if tty:
                    print(f"\r  {done}/{len(todo)}", end="", flush=True)
                elif done % 100 == 0 or done == len(todo):
                    print(f"  {done}/{len(todo)}")
        if tty:
            print()
    return results, checked_ok, reused


def host_of(url: str) -> str:
    return urlparse(url).netloc


# -- Report -------------------------------------------------------------------

def build_report(folder: Path,
                 scan: Scan,
                 results: dict[str, tuple[str, str | None]],
                 from_cache: int) -> list[str]:
    grouped = scan.urls
    broken: dict[str, str] = {}
    for url in grouped:
        kind, reason = results[url]
        if kind != "ok":
            broken[url] = reason or "unknown error"

    order = {"img.mediux.io": 0, "theposterdb.com": 1}
    hosts = sorted({host_of(url) for url in broken},
                   key=lambda h: (order.get(h, 99), h))

    reason_counts: dict[str, int] = {}
    for reason in broken.values():
        reason_counts[reason] = reason_counts.get(reason, 0) + 1

    host_counts: dict[str, int] = {}
    for url in grouped:
        host = host_of(url)
        host_counts[host] = host_counts.get(host, 0) + 1

    lines = [
        "BROKEN IMAGE LINKS REPORT",
        "=" * 60,
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Folder: {folder.as_posix()}",
        f"YAML files scanned: {scan.files}",
        f"Image links found: {len(scan.occurrences)} ({len(grouped)} unique)",
    ]
    for host in sorted(host_counts, key=lambda h: (order.get(h, 99), h)):
        lines.append(f"  {host:24s} {host_counts[host]}")
    lines.append(f"Checked this run: {len(grouped) - from_cache}")
    lines.append(f"Reused from cache: {from_cache}")
    lines.append(f"Healthy links: {len(grouped) - len(broken)}")
    lines.append(f"Dead or unreadable links: {len(broken)}")
    if scan.ignored:
        lines.append(f"Ignored old Mediux API links (not checked): {scan.ignored}")
    if scan.read_errors:
        lines.append(f"Files that could not be read: {len(scan.read_errors)}")

    if reason_counts:
        lines.append("")
        lines.append("Breakdown by reason:")
        for reason, count in sorted(reason_counts.items(), key=lambda item: (-item[1], item[0])):
            lines.append(f"  {count:5d}  {reason}")

    if scan.read_errors:
        lines.append("")
        lines.append("=== FILES THAT COULD NOT BE READ ===")
        lines.extend(f"  {error}" for error in scan.read_errors)

    if not broken:
        lines.append("")
        lines.append("No dead or unreadable images found.")
        return lines

    for host in hosts:
        host_urls = sorted(url for url in broken if host_of(url) == host)
        lines.append("")
        lines.append(f"=== {host} ({len(host_urls)} dead or unreadable) ===")
        for url in host_urls:
            reason = broken[url]
            refs = [occurrence.ref for occurrence in grouped[url]]
            lines.append(f"{url}  -> {reason}")
            for ref in refs[:MAX_REFS_PER_URL]:
                lines.append(f"    {ref}")
            if len(refs) > MAX_REFS_PER_URL:
                lines.append(f"    ... and {len(refs) - MAX_REFS_PER_URL} more occurrence(s)")

    return lines


# -- Main ---------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check img.mediux.io and theposterdb.com image links in Kometa YAML files.")
    parser.add_argument("folder", nargs="?", type=Path, default=DEFAULT_FOLDER,
                        help=f"folder to scan recursively (default: {DEFAULT_FOLDER})")
    parser.add_argument("-o", "--output", type=Path, default=DEFAULT_OUTPUT,
                        help=f"report file (default: {DEFAULT_OUTPUT})")
    parser.add_argument("--workers", type=int, default=8,
                        help="links to check at once (default: 8)")
    parser.add_argument("--timeout", type=float, default=20,
                        help="seconds per request (default: 20)")
    parser.add_argument("--retries", type=int, default=3,
                        help="retries on rate limits, server and network errors (default: 3)")
    parser.add_argument("--mediux-delay", type=float, default=0.0,
                        help="seconds between img.mediux.io requests (default: 0)")
    parser.add_argument("--posterdb-delay", type=float, default=1.0,
                        help="seconds between theposterdb.com requests (default: 1)")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE,
                        help=f"healthy-link cache (default: {DEFAULT_CACHE})")
    parser.add_argument("--no-cache", action="store_true",
                        help="don't read or write the cache")
    parser.add_argument("--recheck", action="store_true",
                        help="ignore cached results and check every link")
    parser.add_argument("--max-age-days", type=float, default=7,
                        help="trust cached healthy links for this many days; 0 = never expire (default: 7)")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # avoid crashes on Windows consoles

    folder = args.folder.expanduser().resolve()
    if not folder.is_dir():
        print(f"Error: {folder} is not a folder", file=sys.stderr)
        return 2

    print(f"Scanning {folder.as_posix()}...")
    scan = scan_folder(folder)
    if not scan.occurrences:
        print("No img.mediux.io or theposterdb.com image links found.")
        return 1 if scan.read_errors else 0

    grouped = scan.urls
    print(f"Found {len(scan.occurrences)} image link(s) ({len(grouped)} unique) "
          f"across {scan.files} YAML file(s).")
    if scan.ignored:
        print(f"Ignoring {scan.ignored} old Mediux API link(s).")

    cache_path = None if args.no_cache else args.cache.expanduser().resolve()
    cached = {} if (args.recheck or cache_path is None) else load_cache(cache_path)

    intervals = {
        "img.mediux.io": args.mediux_delay,
        "theposterdb.com": args.posterdb_delay,
    }
    results, checked_ok, reused = check_links(
        sorted(grouped), cached, args.max_age_days, args.workers,
        args.timeout, args.retries, intervals,
    )

    if cache_path is not None:
        entries = dict(checked_ok)
        for url in reused:
            entries[url] = cached[url]
        save_cache(cache_path, entries)

    broken = [url for url in grouped if results[url][0] != "ok"]
    output = args.output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(build_report(folder, scan, results, len(reused))) + "\n",
                      encoding="utf-8")

    print()
    print(f"Healthy: {len(grouped) - len(broken)}, dead or unreadable: {len(broken)}")
    reasons: dict[str, int] = {}
    for url in broken:
        reason = results[url][1] or "unknown error"
        reasons[reason] = reasons.get(reason, 0) + 1
    for reason, count in sorted(reasons.items(), key=lambda item: (-item[1], item[0])):
        print(f"  {count:5d}  {reason}")
    if scan.read_errors:
        print(f"Files that could not be read: {len(scan.read_errors)}")
    print(f"Report written to: {output}")

    return 1 if broken or scan.read_errors else 0


if __name__ == "__main__":
    sys.exit(main())
