"""#400: listings that share an info.name get separate folders; the old shared layout is migrated."""

import json
import tempfile
import unittest
from pathlib import Path

from pirateface.fleet.store import HeldFile, Store, file_path, on_disk

A, B = "a" * 40, "b" * 40


def _held(infohash, name="Name", path="x.bin", size=4, partial=False, repo="org/Name"):
    return HeldFile(
        path=path, file_root="", infohash=infohash, repo_id=repo, torrent_name=name, size_bytes=size, partial=partial
    )


def _manifest(fleet, *entries):
    (fleet / "state.json").write_text(json.dumps({"entries": [e.__dict__ for e in entries]}))


class PerInfohashDirTests(unittest.TestCase):
    """#400: listings that share an info.name get separate folders; the old shared layout is migrated."""

    def test_same_name_different_infohash_do_not_share_a_path(self):
        self.assertNotEqual(file_path(Path("/f"), _held(A)), file_path(Path("/f"), _held(B)))

    def test_load_moves_old_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            (fleet / "Name").mkdir()
            (fleet / "Name" / "x.bin").write_bytes(b"abcd")
            _manifest(fleet, _held(A))
            Store(fleet).load()
            self.assertEqual((fleet / A / "Name" / "x.bin").read_bytes(), b"abcd")
            self.assertFalse((fleet / "Name" / "x.bin").exists())

    def test_collision_migrates_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            (fleet / "Name").mkdir()
            (fleet / "Name" / "x.bin").write_bytes(b"abcd")
            _manifest(fleet, _held(A), _held(B))
            held = Store(fleet)
            held.load()
            self.assertEqual([on_disk(fleet, e) for e in held.entries], [True, False])
