#!/usr/bin/env python3
"""Synchronize the published Rumble bot catalog into this repository."""

from __future__ import annotations

import argparse
import json
import time
from http.client import HTTPException
from pathlib import Path
from typing import Callable, Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from common import normalized_catalog_bots, read_json, write_json

Fetch = Callable[[str], bytes]

RETRY_DELAYS_SECONDS = (5, 15, 45)


def fetch_source(url: str) -> bytes:
    """Fetch the declared catalog source, trying again after a temporary server or network failure."""
    request = Request(url, headers={"User-Agent": "tank-royale-rumble-data-catalog-sync"})
    for delay in (*RETRY_DELAYS_SECONDS, None):
        try:
            with urlopen(request, timeout=30) as response:
                return response.read()
        except (OSError, HTTPException) as error:
            if delay is None or not is_temporary(error):
                if isinstance(error, OSError):
                    raise
                raise OSError(f"incomplete or invalid HTTP response: {error}") from error
            print(f"catalog source is temporarily unavailable ({error}); trying again in {delay} seconds", flush=True)
            time.sleep(delay)
    raise AssertionError("unreachable")


def is_temporary(error: Exception) -> bool:
    """Tell a failure worth another attempt from a permanent HTTP answer such as 404."""
    return not isinstance(error, HTTPError) or error.code in (408, 429) or error.code >= 500


def source_catalog(url: str, fetch: Fetch) -> dict[str, Any]:
    """Load and minimally validate the generated Rumble bot catalog."""
    try:
        source = json.loads(fetch(url).decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"could not load catalog source `{url}`: {error}") from error
    if not isinstance(source, dict) or source.get("schemaVersion") != 1:
        raise ValueError("catalog source has an unsupported schema")
    source["bots"] = normalized_catalog_bots(source.get("bots"))
    return source


def synchronized_catalog(catalog: dict[str, Any], fetch: Fetch = fetch_source) -> dict[str, Any]:
    """Return the locally stored catalog refreshed from its declared source."""
    source_url = catalog.get("source")
    if not isinstance(source_url, str) or not source_url.startswith("https://"):
        raise ValueError("catalog.json must declare an HTTPS source URL")
    source = source_catalog(source_url, fetch)
    return {
        "schemaVersion": 1,
        "source": source_url,
        "sourceCommit": source.get("commit"),
        "sourceGeneratedAt": source.get("generatedAt"),
        "bots": source["bots"],
    }


def sync(root: Path, fetch: Fetch = fetch_source) -> bool:
    """Refresh catalog.json and report whether its normalized content changed."""
    catalog_path = root / "catalog.json"
    current = read_json(catalog_path)
    synchronized = synchronized_catalog(current, fetch)
    if synchronized == current:
        return False
    write_json(catalog_path, synchronized)
    return True


def main() -> int:
    """Synchronize catalog.json from the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    arguments = parser.parse_args()
    try:
        changed = sync(arguments.root.resolve())
    except (OSError, ValueError) as error:
        print(f"catalog synchronization failed: {error}")
        return 1
    print("synchronized catalog" if changed else "catalog unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
