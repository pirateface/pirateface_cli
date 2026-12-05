"""Path walking and hashing for pf origin: files under each path, sorted.

Tiny files found via directory recursion are noise unless all; explicitly named files are always included.
Each file is hashed; tiny failures are reported and collected as errors, never raised.
"""

import sys
from pathlib import Path

from pirateface._internal.hash import sha256_file
from pirateface.config import MIN_FILE_BYTES


def _expand(paths):
    """Files named by `paths` as a flat list, the explicit ones as a set, and the count of unusable paths.

    A named file is explicit; a named directory contributes its files by recursion (never explicit). A path that is
    neither, or cannot be inspected, is reported and counted rather than raised."""
    files, explicit, errors = [], set(), 0
    for raw in paths:
        path = Path(raw)
        try:
            if path.is_file():
                files.append(path)
                explicit.add(path)
            elif path.is_dir():
                files.extend(f for f in path.rglob("*") if f.is_file())
            else:
                print(f"error: {path} is not a file or directory", file=sys.stderr)
                errors += 1
        except OSError as e:
            print(f"error: {path}: {e}", file=sys.stderr)
            errors += 1
    return files, explicit, errors


def _drop_small(files, explicit):
    """`files` without the tiny files found by recursion, after reporting how many were dropped.

    Explicitly named files are always kept, and a file whose size cannot be read is kept too."""
    kept, skipped = [], 0
    for path in files:
        if path in explicit:
            kept.append(path)
            continue
        try:
            size = path.stat().st_size
        except OSError:
            kept.append(path)
            continue
        if size < MIN_FILE_BYTES:
            skipped += 1
            continue
        kept.append(path)
    if skipped:
        print(f"skipped {skipped} file(s) under {MIN_FILE_BYTES // (1 << 20)} MiB (--all to include)", file=sys.stderr)
    return kept


def _hash_files(files):
    """[(path, sha256, size)] for every readable path, plus the count of files that could not be read."""
    hashed, errors = [], 0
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


def collect(paths, all_files):
    """Returns (hashed, errors): hashed is [(path, sha256, size), ...] sorted by path; errors is a count."""
    files, explicit, errors = _expand(paths)
    files = sorted(set(files), key=str)
    if not all_files:
        files = _drop_small(files, explicit)
    hashed, unreadable = _hash_files(files)
    return hashed, errors + unreadable
