"""The lane file checkpoint: accepted state round trips and every rejection rule discards and clears."""

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import libtorrent as lt

from pirateface.seed import hybrid
from pirateface.seed.hybrid import BLOCK, ceil_blocks
from pirateface.work import checkpoint

TRACKER = "https://example.invalid/announce"


def entry(path, data):
    return {
        "path": path,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "hashes": ["00" * 32, "00" * 32, "00" * 20],
    }


class Checkpoint(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(checkpoint, "STATE_FILE", self.root / "work-lease.json"))
        self.data = {
            "a.bin": b"a" * 600001,
            "b.bin": b"b" * 32768,
            "c.bin": b"c" * 400001,
        }
        self.job = {
            "repoId": "org/model",
            "revision": "abc123",
            "leaseId": "job",
            "files": [
                {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                for path, data in self.data.items()
            ],
        }
        total = sum(map(len, self.data.values()))
        self.plen = hybrid.piece_length(total)
        self.assertGreater(len(self.data["c.bin"]), self.plen)
        self.assertEqual(self.plen % BLOCK, 0)
        self.done = [entry("a.bin", self.data["a.bin"]), entry("b.bin", self.data["b.bin"])]
        self.partial = {
            "path": "c.bin",
            "offset": self.plen,
            "v1": "11" * 20,
            "roots": "22" * 32,
            "sha256": "33" * 40,
        }
        checkpoint.save_files(self.job, self.plen, True, self.done, "base", partial=self.partial)
        self.base_state = checkpoint.files_path("base").read_bytes()
        self.need = self.need_for(self.plen)
        self.assertGreater(self.need, 0)
        self.base_blocks = b"\x5a" * self.need
        checkpoint.blocks_path("base").write_bytes(self.base_blocks)

    def need_for(self, offset):
        blocks = sum(ceil_blocks(item["size"]) for item in self.done)
        return 32 * (blocks + max(offset, 0) // BLOCK)

    def reset(self, lane="lane"):
        checkpoint.files_path(lane).write_bytes(self.base_state)
        checkpoint.blocks_path(lane).write_bytes(self.base_blocks)
        return lane

    def load(self, lane):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = checkpoint.load_progress(self.job, self.plen, True, lane)
        return result, out.getvalue()

    def assert_discarded(self, lane, message):
        result, output = self.load(lane)
        self.assertEqual(result, ([], None))
        self.assertIn(message, output)
        self.assertFalse(checkpoint.files_path(lane).exists(), "progress file was kept")
        self.assertFalse(checkpoint.blocks_path(lane).exists(), "block sidecar was kept")

    def assert_rejected_state(self, mutate, message, lane="lane"):
        self.reset(lane)
        state = json.loads(self.base_state)
        mutate(state)
        checkpoint.files_path(lane).write_bytes(json.dumps(state).encode())
        self.assert_discarded(lane, message)

    def assert_rejected_raw(self, raw, message, lane="raw"):
        self.reset(lane)
        checkpoint.files_path(lane).write_bytes(raw)
        self.assert_discarded(lane, message)

    def save_partial_state(self, lane, **overrides):
        self.reset(lane)
        partial = {**self.partial, **overrides}
        checkpoint.save_files(self.job, self.plen, True, self.done, lane, partial=partial)
        checkpoint.blocks_path(lane).write_bytes(b"\x5a" * self.need_for(partial["offset"]))
        return lane

    def test_round_trip_preserves_done_and_partial(self):
        lane = "roundtrip"
        checkpoint.save_files(self.job, self.plen, True, self.done, lane, partial=self.partial)
        checkpoint.blocks_path(lane).write_bytes(self.base_blocks)
        result, output = self.load(lane)
        done, partial = result
        self.assertEqual(done, self.done)
        self.assertIsNotNone(partial)
        self.assertEqual(set(partial), set(self.partial) | {"checksum"})
        for key, value in self.partial.items():
            self.assertEqual(partial[key], value)
        self.assertIsInstance(partial["checksum"], str)
        self.assertNotIn("Discarded", output)

    def test_no_checkpoint_returns_empty_and_creates_nothing(self):
        result, output = self.load("missing")
        self.assertEqual(result, ([], None))
        self.assertEqual(output, "")
        self.assertFalse(checkpoint.files_path("missing").exists())
        self.assertFalse(checkpoint.blocks_path("missing").exists())

    def test_clear_files_removes_progress_and_blocks_but_keeps_lease(self):
        lease = checkpoint.STATE_FILE
        lease.write_bytes(b'{"lease": "kept"}\n')
        lane = self.reset("clear")
        other = self.reset("other")
        checkpoint.clear_files(lane)
        self.assertFalse(checkpoint.files_path(lane).exists())
        self.assertFalse(checkpoint.blocks_path(lane).exists())
        self.assertEqual(lease.read_bytes(), b'{"lease": "kept"}\n')
        self.assertTrue(checkpoint.files_path(other).exists())
        self.assertTrue(checkpoint.blocks_path(other).exists())

    def test_sorted_files_returns_torrent_order(self):
        source_dir = self.root / "src"
        names = ["z.txt", "dir b/y.txt", "a.txt", "B.txt"]
        for name in names:
            target = source_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"payload " + name.encode())
        files = [{"path": name, "size": 0} for name in names]
        ordered = [item["path"] for item in checkpoint.sorted_files(files)]
        torrent, _, _ = hybrid.build(source_dir, [TRACKER], paths=names)
        decoded = lt.bdecode(torrent)
        entries = decoded[b"info"][b"files"]
        expected = [
            "/".join(part.decode() for part in item[b"path"])
            for item in entries
            if b"p" not in item.get(b"attr", b"") and item[b"path"][0] != b".pad"
        ]
        self.assertEqual(expected, ["B.txt", "a.txt", "dir b/y.txt", "z.txt"])
        self.assertEqual(ordered, expected)
        self.assertNotEqual(names, ordered, "the input must start out of torrent order")

    def test_invalid_json_is_discarded(self):
        lane = self.reset("badjson")
        checkpoint.files_path(lane).write_text("{not json")
        self.assert_discarded(lane, "unusable file checkpoint")

    def test_checkpoint_shape_is_discarded(self):
        self.assert_rejected_raw(b"[1, 2, 3]\n", "unusable file checkpoint", "list")
        self.assert_rejected_state(lambda state: state.pop("job"), "unusable file checkpoint", "nojob")
        for length in (3, 6):

            def resize(state, length=length):
                state["job"] = state["job"][:length] if length < 5 else state["job"] + [0]

            self.assert_rejected_state(resize, "unusable file checkpoint", f"len{length}")

    def test_legacy_four_field_job_is_discarded(self):
        def legacy(state):
            state["job"] = [state["job"][0], state["job"][1], state["job"][2], True]

        self.assert_rejected_state(legacy, "older file-only checkpoint")

    def test_different_job_is_discarded(self):
        variants = {
            "repoId": {**self.job, "repoId": "org/other"},
            "revision": {**self.job, "revision": "other"},
            "path": {**self.job, "files": [{**self.job["files"][0], "path": "x.bin"}, *self.job["files"][1:]]},
            "size": {
                **self.job,
                "files": [{**self.job["files"][0], "size": self.job["files"][0]["size"] + 1}, *self.job["files"][1:]],
            },
            "sha256": {**self.job, "files": [{**self.job["files"][0], "sha256": "0" * 64}, *self.job["files"][1:]]},
        }
        for name, job in variants.items():
            with self.subTest(case=name):
                lane = self.reset("different")
                checkpoint.save_files(job, self.plen, True, self.done, lane, partial=self.partial)
                self.assert_discarded(lane, "different model, revision or file list")

    def test_different_piece_length_or_proofs_is_discarded(self):
        for name, plen, proofs in (("plen", self.plen * 2, True), ("proofs", self.plen, False)):
            with self.subTest(case=name):
                lane = self.reset("config")
                checkpoint.save_files(self.job, plen, proofs, self.done, lane, partial=self.partial)
                self.assert_discarded(lane, "piece length or proof configuration")

    def test_files_list_mismatch_is_discarded(self):
        lane = self.reset("notlist")
        state = json.loads(self.base_state)
        state["files"] = {}
        checkpoint.files_path(lane).write_bytes(json.dumps(state).encode())
        self.assert_discarded(lane, "unusable file checkpoint")
        self.assert_rejected_state(
            lambda state: state.__setitem__("files", state["files"] + [state["files"][0]] * 2),
            "unusable file checkpoint",
            "longer",
        )
        self.assert_rejected_state(
            lambda state: state["files"][0].__setitem__("path", "x.bin"), "unusable file checkpoint", "path"
        )
        self.assert_rejected_state(
            lambda state: state["files"][0].__setitem__("size", 1), "unusable file checkpoint", "size"
        )

    def test_invalid_partial_shape_or_checksum_is_discarded(self):
        lane = self.reset("doneall")
        all_done = [*self.done, entry("c.bin", self.data["c.bin"])]
        checkpoint.save_files(self.job, self.plen, True, all_done, lane, partial=self.partial)
        self.assert_discarded(lane, "unusable file checkpoint")
        self.assert_rejected_state(
            lambda state: state.__setitem__("partial", ["bad"]), "unusable file checkpoint", "nondict"
        )

        def flip(state):
            original = state["partial"]["sha256"]
            state["partial"]["sha256"] = ("34" if original.startswith("33") else "33") + original[2:]

        self.assert_rejected_state(flip, "unusable file checkpoint", "checksum")

    def test_invalid_partial_fields_are_discarded(self):
        cases = (
            ("partial path not next file", {"path": "a.bin"}),
            ("offset zero", {"offset": 0, "v1": "", "roots": ""}),
            ("offset negative", {"offset": -self.plen, "v1": "", "roots": ""}),
            ("offset at file size", {"offset": len(self.data["c.bin"]), "v1": "11" * 20, "roots": "22" * 32}),
            ("offset above file size", {"offset": 2 * self.plen, "v1": "11" * 40, "roots": "22" * 64}),
            ("offset not a multiple of plen", {"offset": self.plen + 1}),
            ("v1 wrong length", {"v1": "11" * 21}),
            ("roots wrong length", {"roots": "22" * 64}),
            ("sha256 wrong length", {"sha256": "33" * 32}),
            ("v1 not hex", {"v1": "zz" * 20}),
            ("roots not hex", {"roots": "zz" * 32}),
            ("sha256 not hex", {"sha256": "zz" * 40}),
        )
        for name, overrides in cases:
            with self.subTest(case=name):
                lane = self.save_partial_state("partial", **overrides)
                self.assert_discarded(lane, "unusable file checkpoint")

    def test_non_integer_partial_offset_is_discarded(self):
        lane = self.reset("floatoffset")
        partial = {**self.partial, "offset": float(self.plen)}
        checkpoint.save_files(self.job, self.plen, True, self.done, lane, partial=partial)
        checkpoint.blocks_path(lane).write_bytes(b"\x5a" * self.need_for(self.plen))
        self.assert_discarded(lane, "unusable file checkpoint")

    def test_non_list_files_without_partial_is_discarded(self):
        lane = self.reset("nofiles")
        checkpoint.save_files(self.job, self.plen, True, self.done, lane)
        checkpoint.blocks_path(lane).write_bytes(b"\x5a" * self.need_for(0))
        state = json.loads(checkpoint.files_path(lane).read_bytes())
        state["files"] = {}
        checkpoint.files_path(lane).write_bytes(json.dumps(state).encode())
        self.assert_discarded(lane, "unusable file checkpoint")

    def test_job_file_list_order_is_normalised(self):
        shuffled = {**self.job, "files": list(reversed(self.job["files"]))}
        self.assertNotEqual([f["path"] for f in shuffled["files"]], [f["path"] for f in self.job["files"]])
        cases = (
            ("save shuffled load sorted", shuffled, self.job, "order-shuffled"),
            ("save sorted load shuffled", self.job, shuffled, "order-sorted"),
        )
        for name, save_job, load_job, lane in cases:
            with self.subTest(case=name):
                self.reset(lane)
                checkpoint.save_files(save_job, self.plen, True, self.done, lane, partial=self.partial)
                checkpoint.blocks_path(lane).write_bytes(self.base_blocks)
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    result = checkpoint.load_progress(load_job, self.plen, True, lane)
                done, partial = result
                self.assertEqual(done, self.done)
                self.assertIsNotNone(partial)
                for key, value in self.partial.items():
                    self.assertEqual(partial[key], value)
                self.assertNotIn("Discarded", out.getvalue())

    def test_block_sidecar_size_rules(self):
        with self.subTest(case="missing sidecar"):
            lane = self.reset("nosidecar")
            checkpoint.blocks_path(lane).unlink()
            self.assert_discarded(lane, "unusable file checkpoint")
        with self.subTest(case="short sidecar"):
            lane = self.reset("short")
            checkpoint.blocks_path(lane).write_bytes(self.base_blocks[: self.need - 1])
            self.assert_discarded(lane, "unusable file checkpoint")
        with self.subTest(case="exact sidecar accepted"):
            lane = self.reset("exact")
            result, output = self.load(lane)
            done, partial = result
            self.assertEqual(done, self.done)
            self.assertIsNotNone(partial)
            self.assertEqual(partial["path"], "c.bin")
            self.assertNotIn("Discarded", output)
        with self.subTest(case="proofs false without sidecar"):
            lane = self.reset("noproofs")
            checkpoint.save_files(self.job, self.plen, False, self.done, lane, partial=self.partial)
            checkpoint.blocks_path(lane).unlink()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                result = checkpoint.load_progress(self.job, self.plen, False, lane)
            self.assertEqual(result[0], self.done)
            self.assertIsNotNone(result[1])
            self.assertNotIn("Discarded", out.getvalue())
