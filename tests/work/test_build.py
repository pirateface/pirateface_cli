"""The build resume path against real payload bytes: foreign checkpoints ignored, corrupt partial sidecar refused."""

import contextlib
import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pirateface import ui
from pirateface.seed import hybrid, proofs
from pirateface.seed.hybrid import BLOCK
from pirateface.work import build, checkpoint, source
from pirateface.work.renewal import Lease


class BuildResume(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(checkpoint, "STATE_FILE", root / "work-lease.json"))
        self.enterContext(patch.dict(os.environ, {"HF_TOKEN": "test-token"}))
        self.enterContext(patch.object(ui, "work_progress", return_value=Mock(disable=True)))
        self.data = {"a": b"a" * 600001, "b": b"b" * 32768, "c": b"c" * 400001}
        self.job = {
            "repoId": "org/model",
            "revision": "abc123",
            "leaseId": "job",
            "files": [
                {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                for path, data in self.data.items()
            ],
        }
        self.total = sum(map(len, self.data.values()))
        self.plen = hybrid.piece_length(self.total)
        self.assertGreater(len(self.data["c"]), self.plen)
        self.trackers = ["https://example.invalid/announce"]
        self.open = self.enterContext(patch.object(source, "_open", side_effect=self.response))

    def response(self, url, headers, path, start, end, timeout, pause):
        data = self.data[path]
        chunk = io.BytesIO(data[start : end + 1])
        chunk.status = 206
        chunk.headers = {"Content-Range": f"bytes {start}-{min(end, len(data) - 1)}/{len(data)}"}
        chunk.geturl = lambda: url
        return chunk, len(data)

    def run_build(self, lane, saved, blocks=True, threads=1):
        lease = Lease("key", "job", self.total)
        with patch.object(lease, "renew", return_value=200), patch.object(lease, "start"):
            if blocks:
                with proofs.BlockHashes(checkpoint.blocks_path(lane)) as hashes:
                    return build.build(
                        self.job, "key", self.trackers, lane, hashes, saved=saved, lease=lease, threads=threads
                    )
            return build.build(self.job, "key", self.trackers, lane, None, saved=saved, lease=lease, threads=threads)

    def test_foreign_checkpoint_is_ignored_end_to_end(self):
        expected = self.run_build("fresh", None)
        foreign_job = {**self.job, "repoId": "org/other-model"}
        foreign_done = [
            {"path": "a", "size": len(self.data["a"]), "sha256": "0" * 64, "hashes": ["00" * 32, "00" * 32, "00" * 20]},
            {"path": "b", "size": len(self.data["b"]), "sha256": "1" * 64, "hashes": ["00" * 32, "00" * 32, "00" * 20]},
        ]
        checkpoint.save_files(foreign_job, self.plen, True, foreign_done, "foreign")
        need = 32 * (hybrid.ceil_blocks(len(self.data["a"])) + hybrid.ceil_blocks(len(self.data["b"])))
        checkpoint.blocks_path("foreign").write_bytes(b"\x00" * need)
        self.open.reset_mock()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            saved = checkpoint.load_progress(self.job, self.plen, True, "foreign")
        self.assertEqual(saved, ([], None))
        self.assertIn("different model, revision or file list", out.getvalue())
        self.assertFalse(checkpoint.files_path("foreign").exists())
        self.assertFalse(checkpoint.blocks_path("foreign").exists())
        result = self.run_build("foreign", saved)
        self.assertEqual(result, expected)
        calls = self.open.call_args_list
        self.assertEqual({call.args[2] for call in calls}, set(self.data))
        self.assertTrue(all(call.args[3] == 0 for call in calls))

    def test_corrupt_partial_sidecar_region_is_refused_before_opening_sources(self):
        save = checkpoint.save_files

        def interrupt(*args, **kwargs):
            save(*args, **kwargs)
            if kwargs.get("partial"):
                raise KeyboardInterrupt

        with patch.object(checkpoint, "save_files", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.run_build("partial", None)
        sidecar = checkpoint.blocks_path("partial")
        data = bytearray(sidecar.read_bytes())
        region = (self.plen // BLOCK) * 32
        self.assertGreaterEqual(len(data), region)
        data[len(data) - region + 5] ^= 0xFF
        sidecar.write_bytes(bytes(data))
        saved = checkpoint.load_progress(self.job, self.plen, True, "partial")
        done, partial = saved
        self.assertEqual(done, [])
        self.assertIsNotNone(partial)
        self.assertEqual(partial["path"], "a")
        self.assertEqual(partial["offset"], self.plen)
        self.open.reset_mock()
        lease = Lease("key", "job", self.total)
        with (
            patch.object(lease, "renew", return_value=200) as renew,
            patch.object(lease, "start"),
            proofs.BlockHashes(sidecar) as blocks,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(ValueError):
                build.build(self.job, "key", self.trackers, "partial", blocks, saved=saved, lease=lease, threads=1)
            renew.assert_not_called()
        self.assertEqual(self.open.call_args_list, [])

    def test_internal_saved_progress_fallback_discards_foreign_checkpoint(self):
        expected = self.run_build("fresh", None)
        foreign_job = {**self.job, "revision": "other-revision"}
        foreign_done = [
            {"path": "a", "size": len(self.data["a"]), "sha256": "0" * 64, "hashes": ["00" * 32, "00" * 32, "00" * 20]}
        ]
        checkpoint.save_files(foreign_job, self.plen, False, foreign_done, "fallback")
        self.open.reset_mock()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = self.run_build("fallback", None, blocks=False)
        self.assertIn("different model, revision or file list", out.getvalue())
        self.assertEqual(result, expected)
        calls = self.open.call_args_list
        self.assertEqual({call.args[2] for call in calls}, set(self.data))
        self.assertTrue(all(call.args[3] == 0 for call in calls))
