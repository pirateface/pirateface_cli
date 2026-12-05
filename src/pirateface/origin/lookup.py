"""Origin lookup for pf origin: live trust-API (POST {base}/api/trust/by-sha256) or offline --index."""

import gzip
import json
import os
import re
import sys

from pirateface._internal.http import NO_REDIRECTS, request_json
from pirateface.config import API

MAX_HASHES_PER_CALL = 200  # the site's documented cap
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")


def base():
    return (os.environ.get("PF_API_BASE") or API).rstrip("/")


def load_index(path):
    """{sha256: [row, ...]} from a trust-index.jsonl.gz; unreadable lines are skipped with a note."""
    rows = {}
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError as e:
                print(f"warning: {path} line {lineno}: {e}", file=sys.stderr)
                continue
            if not isinstance(obj, dict):
                continue
            digest = obj.get("sha256")
            if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                continue
            rows.setdefault(digest.lower(), []).append(obj)
    return rows


def lookup_live(base_url, hashes):
    """{sha256: [rows]} for hashes from the site, tolerating omitted keys and empty results."""
    out = {}
    for i in range(0, len(hashes), MAX_HASHES_PER_CALL):
        chunk = hashes[i : i + MAX_HASHES_PER_CALL]
        status, body = request_json(
            f"{base_url}/api/trust/by-sha256",
            30,
            headers={"Content-Type": "application/json"},
            policy=NO_REDIRECTS,
            method="POST",
            data=json.dumps({"hashes": chunk}).encode(),
        )
        if status != 200:
            raise ValueError(f"the site answered HTTP {status}")
        if not isinstance(body, dict):
            raise TypeError("the site's answer was not a JSON object")
        results = body.get("results")
        if results is None:
            results = {}
        if not isinstance(results, dict):
            raise TypeError("the site's answer had a malformed results map")
        for digest in chunk:
            rows = results.get(digest) or results.get(digest.lower()) or []
            if not isinstance(rows, list):
                raise TypeError(f"the site's answer was malformed for {digest}")
            out[digest] = [r for r in rows if isinstance(r, dict)]
    return out
