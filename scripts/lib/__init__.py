"""Shared code for the Kometa poster-set scripts.

Layout:

    errors.py    exception types
    console.py   stderr output helpers
    paths.py     metadata and cache locations
    naming.py    filenames and provider keys
    ids.py       ProviderIds: which ID Kometa should key a title on
    model.py     TitleEntry: the source-independent content of one file
    render.py    TitleEntry -> YAML text
    writer.py    writing files and removing generated duplicates
    cache.py     JSON cache with per-prefix TTLs and ETags
    http.py      requests wrapper with retries, Retry-After and a polite delay
    cli.py       argument parsing and the per-set run loop both scripts share

    mediux/      the Mediux public API as a source
    tpdb/        ThePosterDB page scraping as a source
"""
