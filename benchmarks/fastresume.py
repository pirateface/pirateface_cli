"""Measure peak RSS for one operation in a fresh Linux or macOS process.

Run from the patched checkout with both trees using the same installed dependencies.
For example, after 'uv sync --frozen' and 'git worktree add --detach ../base HEAD^':

    for tree in ../base .; do
        for op in read write stale; do
            PYTHONPATH="$tree/src" .venv/bin/python -BP benchmarks/fastresume.py "$tree" "$op"
        done
    done

Only the file wrapper is under test. Native serialization and parsing are stubbed.
"""

import argparse
import contextlib
import resource
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pirateface.fleet import resume


def measure(root, operation, size):
    key = "a" * 40
    path = resume._path(root, key)
    hashes = SimpleNamespace(get_best=lambda: key)
    ti = SimpleNamespace(total_size=lambda: 100 * (size + 1024), info_hashes=lambda: hashes)
    if operation == "write":
        handle = SimpleNamespace(
            lock=contextlib.nullcontext(),
            status=lambda: SimpleNamespace(state=resume.lt.torrent_status.seeding),
            torrent_file=lambda: ti,
        )
        resume.expect(root, key, ti)
        with patch.object(resume.alerts, "resume_data", return_value=b"x" * size):
            if not resume._save_one(root, key, handle) or path.stat().st_size != size + 3:
                raise RuntimeError("wrong record size or save failed")
        return

    atp = SimpleNamespace(ti=ti, save_path="", flags=0, trackers=[], tracker_tiers=[], renamed_files={})
    path.parent.mkdir()
    with path.open("wb") as stream:
        stream.write(b"{}\n" if operation == "read" else b"[]\n")
        stream.truncate(size + 3)

    def parse(blob):
        if len(blob) != size:
            raise ValueError("wrong payload size")
        return SimpleNamespace(info_hashes=hashes)

    with patch.object(resume.lt, "read_resume_data", side_effect=parse) as parser:
        result = resume.attach_resume(atp, root, key)
        valid = operation == "read"
        if (result is not None) != valid or parser.call_count != int(valid):
            raise RuntimeError("unexpected resume result")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tree", type=Path)
    parser.add_argument("operation", choices=("read", "write", "stale"))
    parser.add_argument("--mib", type=int, default=266)
    args = parser.parse_args()
    if args.mib <= 0 or sys.platform not in ("linux", "darwin"):
        parser.error("use a positive payload size on Linux or macOS")
    source = Path(resume.__file__).resolve()
    if source != (args.tree / "src/pirateface/fleet/resume.py").resolve():
        parser.error(f"unexpected import from {source}, check PYTHONPATH")
    with tempfile.TemporaryDirectory() as tmp, patch.object(resume, "_snapshot", return_value={}):
        measure(Path(tmp), args.operation, args.mib << 20)
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        mib = rss / (1024**2 if sys.platform == "darwin" else 1024)
        print(f"{args.tree} {args.operation} {args.mib} MiB payload, {mib:.1f} MiB peak RSS")


if __name__ == "__main__":
    main()
