#!/usr/bin/env python3
"""
Migrate old MediUX asset links in YAML files to the new image host.

  old:  https://api.mediux.pro/assets/<id>
  new:  https://img.mediux.io/assets/original/<id>.<ext>

The new links need the file extension, which the old ones don't have. Rather
than guessing it by probing the image host, the script asks the Mediux API
(GET /assets/<id>) for each asset's real extension. That is one small request
per asset, works for every file type, and makes each replacement exact.

Works with Kometa's data/ tree: subfolders are scanned by default, so pointing
the script at data/ covers data/collections/**, data/metadata/** and
data/playlists/** in one run. Merged files written by scripts/merge_data.py
(*-metadata.yml and *-collection.yml) are skipped; the per-title source files
they are built from are what gets migrated.

Examples:
  python scripts/mediux_url_swap.py data --dry-run    # check links, show changes
  python scripts/mediux_url_swap.py data               # apply changes
  python scripts/mediux_url_swap.py data --backup      # keep .bak copies
  python scripts/mediux_url_swap.py data --no-recursive  # this folder only
  python scripts/mediux_url_swap.py data --recheck     # ignore the cache

Results of the API lookups are saved to a cache file (mediux_url_cache.json in
the current folder by default) so a second run does not ask about the same
asset again. Links that could not be replaced are also written to
config/reports/custom/unresolved_mediux.txt. Only standard-library Python 3.8+
is needed.
"""
import argparse
import json
import os
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

API_BASE = "https://api.mediux.io"
NEW_BASE = "https://img.mediux.io/assets/original"
BASE = Path(__file__).resolve().parent.parent
DEFAULT_REPORT = BASE / "config" / "reports" / "custom" / "unresolved_mediux.txt"
YAML_EXTS = {".yml", ".yaml"}
# Merged output from scripts/merge_data.py; skip it so source files are migrated once.
MERGE_SUFFIXES = ("-metadata.yml", "-collection.yml")
USER_AGENT = "Mozilla/5.0 (compatible; mediux-url-migrate/2.0)"
RETRY_STATUSES = {429, 500, 502, 503, 504}
CACHE_VERSION = 2

# Directories that never hold Kometa YAML and can be very large.
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__",
             ".ruff_cache", ".mypy_cache", ".pytest_cache"}

# Mediux asks for a long wait when it rate limits without a Retry-After header.
RATE_LIMIT_WAIT = 600

# Old-style link: api.mediux.pro (or .io if a plain replace already ran) /assets/<id>,
# with an optional extension and query string, which are dropped.
OLD_RE = re.compile(
    rb"https?://api\.mediux\.(?:pro|io)/assets/(?P<id>[A-Za-z0-9_-]+)"
    rb"(?:\.[A-Za-z0-9]{2,5})?"
    rb"(?:\?[^\s\"'#,\]\}]*)?"
)


# ---------------------------------------------------------------- link checks

def retry_after(headers, default):
    """Seconds to wait from a Retry-After header, or default."""
    value = headers.get("Retry-After") if headers else None
    if not value:
        return default
    value = value.strip()
    if value.isdigit():
        return int(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return default
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0, int((when - datetime.now(timezone.utc)).total_seconds()))


def resolve(asset_id, timeout, retries):
    """Ask the API for an asset's extension and build its new URL.

    Returns ("found", url) when the API knows the asset,
    ("missing", None) when the asset is gone (404/410), or
    ("error", reason) when it could not be read. Nothing is guessed.
    """
    lookup_id = asset_id.lower()
    api_url = f"{API_BASE}/assets/{lookup_id}"
    delay = 10.0
    last = "unknown error"

    for attempt in range(retries + 1):
        request = Request(api_url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        })
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            if error.code in (404, 410):
                return ("missing", None)
            last = f"HTTP {error.code}"
            if error.code in RETRY_STATUSES and attempt < retries:
                wait = retry_after(
                    error.headers,
                    RATE_LIMIT_WAIT if error.code == 429 else delay,
                )
                time.sleep(wait)
                delay = min(delay * 2, 300)
                continue
            return ("error", last)
        except (URLError, OSError, ValueError) as error:
            last = f"network error: {getattr(error, 'reason', error)}"
            if attempt < retries:
                time.sleep(delay)
                delay = min(delay * 2, 300)
                continue
            return ("error", last)

        data = payload.get("data") if isinstance(payload, dict) else None
        extension = data.get("extension") if isinstance(data, dict) else None
        if isinstance(extension, str) and extension.strip():
            ext = extension.strip().lower().lstrip(".")
            return ("found", f"{NEW_BASE}/{lookup_id}.{ext}")
        return ("error", "API response had no asset extension")

    return ("error", last)


# ---------------------------------------------------------------------- cache

def load_cache(path):
    """Return {asset_id: {"url": ...} | {"missing": True}} from the cache."""
    if not path or not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(f"Warning: couldn't read cache {path}, starting fresh")
        return {}
    if payload.get("version") != CACHE_VERSION or not isinstance(payload.get("assets"), dict):
        print(f"Warning: ignoring cache {path} written by an older version")
        return {}
    return payload["assets"]


def save_cache(path, assets):
    if not path:
        return
    try:
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(
            json.dumps({"version": CACHE_VERSION, "assets": assets},
                       indent=2, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(temp, path)
    except OSError as e:
        print(f"Warning: couldn't save cache {path}: {e}")


# ----------------------------------------------------------------------- main

def find_yaml_files(folder, recursive):
    iterator = folder.rglob("*") if recursive else folder.glob("*")
    files = []
    for path in iterator:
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
    return sorted(files)


def build_unresolved_lines(unresolved, results):
    """Lines describing asset IDs that could not be replaced."""
    if not unresolved:
        return ["Unresolved asset IDs (left as-is): 0"]

    missing = [i for i in unresolved if results[i][0] == "missing"]
    errored = [i for i in unresolved if results[i][0] == "error"]
    lines = [f"Unresolved asset IDs (left as-is): {len(unresolved)}"]
    if missing:
        lines.append(f"  Mediux API reports these as gone ({len(missing)}):")
        for i in sorted(missing):
            lines.append(
                f"    {i}  [{', '.join(unresolved[i][:3])}"
                f"{' ...' if len(unresolved[i]) > 3 else ''}]")
    if errored:
        lines.append(f"  These could not be read ({len(errored)}):")
        for i in sorted(errored):
            lines.append(
                f"    {i}  {results[i][1]}  [{', '.join(unresolved[i][:3])}"
                f"{' ...' if len(unresolved[i]) > 3 else ''}]")
    return lines


def write_report(path, lines):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"Report written to: {path}")
    except OSError as e:
        print(f"Warning: could not write report {path}: {e}")


def main():
    ap = argparse.ArgumentParser(
        description="Migrate api.mediux.pro asset links to img.mediux.io (verified) in YAML files.")
    ap.add_argument("folder", type=Path,
                    help="folder to scan; point this at Kometa's data folder")
    ap.add_argument("-n", "--dry-run", action="store_true",
                    help="check links and show what would change, without editing any YAML")
    ap.add_argument("-r", "--recursive", action="store_true", default=True,
                    help="also process YAML files in subfolders (the default)")
    ap.add_argument("--no-recursive", dest="recursive", action="store_false",
                    help="only process YAML files directly in the given folder")
    ap.add_argument("-b", "--backup", action="store_true",
                    help="save a <file>.bak copy before modifying each file")
    ap.add_argument("--workers", type=int, default=4,
                    help="how many assets to look up at once (default: 4)")
    ap.add_argument("--timeout", type=float, default=15, help="seconds per request (default: 15)")
    ap.add_argument("--retries", type=int, default=3,
                    help="retries on rate limits / server / network errors (default: 3)")
    ap.add_argument("--cache", type=Path, default=Path("mediux_url_cache.json"),
                    help="where to save API lookup results (default: ./mediux_url_cache.json)")
    ap.add_argument("--no-cache", action="store_true", help="don't read or write the cache file")
    ap.add_argument("--recheck", action="store_true",
                    help="ignore cached results and check every link again")
    ap.add_argument("--report", type=Path, default=DEFAULT_REPORT,
                    help=f"where to write unresolved links (default: {DEFAULT_REPORT})")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # avoid crashes on Windows consoles

    folder = args.folder.expanduser().resolve()
    if not folder.is_dir():
        print(f"Error: {folder} is not a folder", file=sys.stderr)
        return 2
    cache_path = None if args.no_cache else args.cache.expanduser().resolve()
    report_path = args.report.expanduser().resolve()

    print("DRY RUN - no YAML files will be changed" if args.dry_run else "APPLYING CHANGES")
    print(f"Folder: {folder}{' (recursive)' if args.recursive else ''}")
    print(f"New links: {NEW_BASE}/<id>.<ext>\n")

    # 1. Read files and collect asset IDs (raw bytes keep encoding/line endings intact)
    files = {}
    ids = set()
    read_errors = 0
    for path in find_yaml_files(folder, args.recursive):
        try:
            data = path.read_bytes()
        except OSError as e:
            print(f"  ! could not read {path}: {e}")
            read_errors += 1
            continue
        found = [m.group("id").decode("ascii") for m in OLD_RE.finditer(data)]
        if found:
            files[path] = data
            ids.update(found)

    if not ids:
        print("No old MediUX asset links found.")
        write_report(report_path, build_unresolved_lines({}, {}))
        return 1 if read_errors else 0
    print(f"Found {len(ids)} unique asset ID(s) across {len(files)} file(s).")

    # 2. Look up extensions (cached results first)
    cache = {} if args.recheck else load_cache(cache_path)
    results = {}  # id -> ("found", url) | ("missing", None) | ("error", reason)
    for i in ids:
        entry = cache.get(i)
        if not isinstance(entry, dict):
            continue
        url = entry.get("url")
        if isinstance(url, str) and url.startswith(NEW_BASE + "/"):
            results[i] = ("found", url)
        elif entry.get("missing") is True:
            results[i] = ("missing", None)
    todo = sorted(ids - results.keys())
    if results:
        print(f"Using {len(results)} cached result(s).")
    if todo:
        print(f"Looking up {len(todo)} asset(s) on api.mediux.io...")
        tty = sys.stdout.isatty()
        done = 0
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {pool.submit(resolve, i, args.timeout, args.retries): i for i in todo}
            for fut in as_completed(futures):
                i = futures[fut]
                results[i] = fut.result()
                if results[i][0] == "found":
                    cache[i] = {"url": results[i][1]}
                elif results[i][0] == "missing":
                    cache[i] = {"missing": True}
                done += 1
                if tty:
                    print(f"\r  {done}/{len(todo)}", end="", flush=True)
                elif done % 50 == 0 or done == len(todo):
                    print(f"  {done}/{len(todo)}")
        if tty:
            print()
        if not args.no_cache:
            save_cache(cache_path, cache)
    print()

    # 3. Rewrite files
    def replacement(m):
        status, value = results[m.group("id").decode("ascii")]
        return value.encode("ascii") if status == "found" else m.group(0)

    changed_files = replaced = write_errors = 0
    unresolved = {}  # id -> list of "file:line"
    for path, data in files.items():
        rel = path.relative_to(folder)
        new_data = OLD_RE.sub(replacement, data)

        hits = 0
        lines_out = []
        for num, line in enumerate(data.splitlines(), start=1):
            matches = list(OLD_RE.finditer(line))
            if not matches:
                continue
            notes = []
            for m in matches:
                aid = m.group("id").decode("ascii")
                status, value = results[aid]
                if status == "found":
                    hits += 1
                else:
                    unresolved.setdefault(aid, []).append(f"{rel}:{num}")
                    notes.append(f"{aid}: " + ("asset is gone" if status == "missing"
                                               else f"lookup failed ({value})"))
            new_line = OLD_RE.sub(replacement, line)
            lines_out.append((num, line, new_line, notes))

        if hits:
            changed_files += 1
            replaced += hits
        verb = "would replace" if args.dry_run else "replaced"
        print(f"  {rel}: {verb} {hits} link(s)"
              + (f", {sum(len(n) for *_, n in lines_out)} unresolved" if any(n for *_, n in lines_out) else ""))
        if args.dry_run:
            for num, before, after, notes in lines_out:
                print(f"    L{num}:")
                print(f"      - {before.decode('utf-8', 'replace').strip()}")
                if after != before:
                    print(f"      + {after.decode('utf-8', 'replace').strip()}")
                for note in notes:
                    print(f"      ! left unchanged - {note}")
            continue

        if new_data != data:
            try:
                if args.backup:
                    shutil.copy2(path, path.with_name(path.name + ".bak"))
                path.write_bytes(new_data)  # in place, keeps ownership/permissions
            except OSError as e:
                print(f"  ! could not write {path}: {e}")
                write_errors += 1

    # 4. Summary
    print()
    print(f"Files with old links: {len(files)}")
    print(f"{'Files that would change' if args.dry_run else 'Files changed'}: {changed_files}")
    print(f"{'Links that would be replaced' if args.dry_run else 'Links replaced'}: {replaced}")

    unresolved_lines = build_unresolved_lines(unresolved, results)
    print("\n".join(unresolved_lines))
    if read_errors or write_errors:
        print(f"Read/write errors: {read_errors + write_errors}")

    write_report(report_path, unresolved_lines)

    if args.dry_run and changed_files:
        print("\nRun again without --dry-run to apply.")

    return 1 if (unresolved or read_errors or write_errors) else 0


if __name__ == "__main__":
    sys.exit(main())
