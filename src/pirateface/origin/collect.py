"""Path walking and hashing for pf origin: files under each path, sorted.

Tiny files found via directory recursion are noise unless all; explicitly named files are always included.
Each file is hashed; tiny failures are reported and collected as errors, never raised.
"""

import sys
from pathlib import Path

from pirateface._internal.hash import sha256_file
from pirateface.config import MIN_FILE_BYTES


def collect(paths, all_files):
    """Returns (hashed, errors): hashed is [(path, sha256, size), ...] sorted by path; errors is a count."""
    entries = []  # (path, explicit)
    errors = 0
    for raw in paths:
        path = Path(raw)
        try:
            if path.is_file():
                entries.append((path, True))
            elif path.is_dir():
                entries.extend((f, False) for f in path.rglob("*") if f.is_file())
            else:
                print(f"error: {path} is not a file or directory", file=sys.stderr)
                errors += 1
        except OSError as e:
            print(f"error: {path}: {e}", file=sys.stderr)
            errors += 1
    seen = {}
    for path, explicit in entries:
        # explicit paths win over recursion duplicates
        seen[path] = explicit or seen.get(path, False)
    files = sorted(seen, key=str)
    if not all_files:
        kept, skipped = [], 0
        for f in files:
            if seen[f]:
                kept.append(f)
                continue
            try:
                size = f.stat().st_size
            except OSError:
                kept.append(f)
                continue
            if size < MIN_FILE_BYTES:
                skipped += 1
                continue
            kept.append(f)
        if skipped:
            print(
                f"skipped {skipped} file(s) under {MIN_FILE_BYTES // (1 << 20)} MiB (--all to include)", file=sys.stderr
            )
        files = kept
    hashed = []
    for path in files:
        try:
            digest = sha256_file(path)
            size = path.stat().st_size
        except OSError as e:
            print(f"error: {path} could not be read ({e})", file=sys.stderr)
            errors += 1
            continue
        hashed.append((path, digest, size))
    return hashed, errors
