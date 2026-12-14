"""Atomic writes keep overlapping callers' temporary files separate."""

import importlib.util
import tempfile
import unittest
from pathlib import Path

# Exercise the helper without loading the optional download dependencies.
_SPEC = importlib.util.spec_from_file_location(
    "atomic_helper", Path(__file__).resolve().parents[1] / "src/pirateface/_internal/atomic.py"
)
atomic = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(atomic)


class AtomicWrites(unittest.TestCase):
    def test_overlapping_writes_never_modify_a_published_file(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "state.json"
            dest.write_bytes(b"original")
            with atomic._temp_dest(dest) as first, first.open("wb") as writer:
                writer.write(b"first")
                writer.flush()
                atomic.write_bytes(dest, b"second")
                writer.write(b" complete")
                writer.flush()
                self.assertEqual(dest.read_bytes(), b"second")
            self.assertEqual(dest.read_bytes(), b"first complete")
            self.assertEqual(list(Path(directory).iterdir()), [dest])

    def test_failed_write_keeps_destination_and_removes_temporary_file(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "state.json"
            dest.write_bytes(b"original")
            with self.assertRaisesRegex(ValueError, "incomplete"), atomic._temp_dest(dest) as tmp:
                tmp.write_bytes(b"partial")
                raise ValueError("incomplete")
            self.assertEqual(dest.read_bytes(), b"original")
            self.assertEqual(list(Path(directory).iterdir()), [dest])

    def test_explicit_mode_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "state.json"
            atomic.write_bytes(dest, b"private", mode=0o600)
            self.assertEqual(dest.stat().st_mode & 0o777, 0o600)

    def test_copy_replaces_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            source, dest = (Path(directory) / name for name in ("source", "destination"))
            source.write_bytes(b"copied")
            dest.write_bytes(b"original")
            atomic.copy_file(source, dest)
            self.assertEqual(dest.read_bytes(), b"copied")
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ["destination", "source"])
