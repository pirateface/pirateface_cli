"""One rescue lease, multiple streams. No network, account or user checkpoints."""

import _thread
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from pirateface import cli, ui
from pirateface.seed import hybrid, proofs, user
from pirateface.work import build, checkpoint, hf_file, runner, site, source
from pirateface.work.errors import WorkError, WorkUnreachable
from pirateface.work.renewal import Lease


class ParallelWork(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(checkpoint, "STATE_FILE", root / "work-lease.json"))
        self.enterContext(patch.dict(os.environ, {"HF_TOKEN": "test-token"}))
        self.enterContext(patch.object(ui, "work_progress", return_value=Mock(disable=True)))
        self.data = {"a": b"a" * 600001, "b": b"b" * 32768, "c": b"c" * 17}
        self.job = {
            "repoId": "org/model",
            "revision": "abc1230123456789abcdef0123456789abcdef01",
            "leaseId": "job",
            "files": [
                {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                for path, data in self.data.items()
            ],
        }
        self.total = sum(map(len, self.data.values()))
        self.plen = hybrid.piece_length(self.total)
        self.trackers = ["https://example.invalid/announce"]
        self.open = self.enterContext(patch.object(hf_file, "Download", side_effect=self.response))

    def response(self, url, headers, path, offset, size, connections):
        yield self.data[path][offset:]

    def build(self, lane, threads, max_download_rate=None):
        lease = Lease("key", "job", self.total)
        with (
            patch.object(lease, "renew", return_value=200),
            patch.object(lease, "start"),
            proofs.BlockHashes(checkpoint.blocks_path(lane)) as blocks,
        ):
            result = build.build(
                self.job,
                "key",
                self.trackers,
                lane,
                blocks,
                max_download_rate=max_download_rate,
                lease=lease,
                threads=threads,
            )
            proof = blocks.siblings([("a", 1), ("b", 0), ("c", 0)], self.plen)
        self.assertEqual(lease.done, self.total)
        self.assertEqual(checkpoint.blocks_path(lane).stat().st_size, 32 * 40)  # 37 + 2 + 1 blocks, each once
        return result, proof

    def test_out_of_order_streams_match_sequential_bytes_manifest_and_proofs(self):
        expected = self.build("serial", 1)
        second_done = threading.Event()

        def concurrent(url, headers, path, offset, size, connections):
            if path == "a":
                self.assertTrue(second_done.wait(5), "the second file must run concurrently")
            yield self.data[path][offset:]
            if path == "b":
                second_done.set()

        self.open.side_effect = concurrent
        self.assertEqual(self.build("parallel", 2), expected)

    def test_failed_stream_preserves_completed_prefix_and_resumes(self):
        expected = self.build("serial", 1)

        def fail_second(url, headers, path, offset, size, connections):
            if path == "b":
                raise WorkUnreachable("offline")
            return self.response(url, headers, path, offset, size, connections)

        self.open.side_effect = fail_second
        with self.assertRaisesRegex(WorkUnreachable, "offline"):
            self.build("resume", 2)
        done, partial = checkpoint.load_progress(self.job, self.plen, True, "resume")
        self.assertEqual([entry["path"] for entry in done], ["a"])
        self.assertIsNone(partial)
        self.open.side_effect = self.response
        self.open.reset_mock()
        self.assertEqual(self.build("resume", 3), expected)
        self.assertEqual({call.args[2] for call in self.open.call_args_list}, {"b", "c"})
        for call in self.open.call_args_list:
            self.assertEqual(call.args[3], 0)

    def finish_all_but(self, lane, *stuck, error=WorkUnreachable):
        """A run in which every other file is finished before the stuck ones fail."""

        def fails(url, headers, path, offset, size, connections):
            if path in stuck:
                while len(json.loads(checkpoint.files_path(lane).read_text())["files"] + self.later(lane)) < others:
                    time.sleep(0.01)
                raise error("no bytes")
            yield self.data[path][offset:]

        others = len(self.data) - len(stuck)
        checkpoint.save_files(self.job, self.plen, True, [], lane)
        with patch.object(hf_file, "Download", side_effect=fails), self.assertRaises(error):
            self.build(lane, len(stuck) + 1)

    def later(self, lane):
        return json.loads(checkpoint.files_path(lane).read_text()).get("later", [])

    def test_files_finished_after_a_stuck_one_are_kept_and_resume_with_any_number_of_threads(self):
        for threads in (1, 2):
            with self.subTest(threads=threads):
                self.data = {"a": b"a" * 600001, "b": b"b" * 32768, "c": b"c" * 17}
                expected, lane = self.build("serial", 1), f"stuck{threads}"
                self.finish_all_but(lane, "b")
                saved = json.loads(checkpoint.files_path(lane).read_text())
                self.assertEqual(
                    ([f["path"] for f in saved["files"]], [f["path"] for f in self.later(lane)]), (["a"], ["c"])
                )
                self.open.reset_mock()
                self.assertEqual(self.build(lane, threads), expected)
                self.assertEqual([call.args[2] for call in self.open.call_args_list], ["b"])

    def test_a_partial_file_before_finished_ones_resumes_at_its_offset(self):
        expected = self.build("serial", 1)
        self.finish_all_but("gap", "a")
        save = checkpoint.save_files

        def interrupt(*args, **kwargs):
            save(*args, **kwargs)
            if kwargs.get("partial"):
                raise KeyboardInterrupt

        with patch.object(checkpoint, "save_files", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.build("gap", 1)
        self.open.reset_mock()
        self.assertEqual(self.build("gap", 1), expected)
        self.assertEqual([call.args[2:4] for call in self.open.call_args_list], [("a", self.plen)])

    def test_later_files_that_do_not_belong_to_the_job_are_discarded(self):
        def path_twice(saved):
            saved["later"][0] = saved["files"][0]

        def unknown_path(saved):
            saved["later"][0]["path"] = "z"

        def other_size(saved):
            saved["later"][0]["size"] += 1

        def other_digest(saved):
            saved["later"][0]["sha256"] = "0" * 64

        for damage in (path_twice, unknown_path, other_size, other_digest):
            with self.subTest(damage.__name__):
                self.finish_all_but("bad", "b")
                saved = json.loads(checkpoint.files_path("bad").read_text())
                damage(saved)
                checkpoint.files_path("bad").write_text(json.dumps(saved))
                self.assertEqual(checkpoint.load_progress(self.job, self.plen, True, "bad"), ([], None))

    def test_ctrl_c_does_not_wait_for_a_file_that_hangs(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def hangs(url, headers, path, offset, size, connections):
            if path == "b":
                threading.Timer(0.3, _thread.interrupt_main).start()
                release.wait(30)
            yield self.data[path][offset:]

        started = time.monotonic()
        with (
            patch.object(hybrid, "STOP_SECONDS", 0.5),
            patch.object(hf_file, "Download", side_effect=hangs),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.build("stop", 2)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(
            [f["path"] for f in checkpoint.load_progress(self.job, self.plen, True, "stop")[0]], ["a", "c"]
        )

    def test_existing_partial_resumes_at_piece_offset(self):
        try:
            build.ResumableSHA256()
        except RuntimeError:
            self.skipTest("native piece checkpoints unavailable")
        expected = self.build("serial", 1)
        save = checkpoint.save_files

        def interrupt(*args, **kwargs):
            save(*args, **kwargs)
            if kwargs.get("partial"):
                raise KeyboardInterrupt

        with patch.object(checkpoint, "save_files", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.build("resume", 1)
        self.open.reset_mock()
        self.assertEqual(self.build("resume", 3), expected)
        self.assertEqual(self.open.call_args_list[0].args[2:4], ("a", self.plen))

    def test_bad_source_digest_is_rejected(self):
        self.data["c"] = b"x" * 17
        expected_sha = next(f["sha256"] for f in self.job["files"] if f["path"] == "c")
        actual_sha = hashlib.sha256(self.data["c"]).hexdigest()
        with self.assertRaises(WorkError) as error:
            self.build("bad", 2)
        self.assertEqual(
            str(error.exception),
            f"c does not match its LFS SHA-256 at {self.job['revision'][:12]}: expected {expected_sha}, got {actual_sha}.",
        )

    def test_each_stream_uses_the_configured_hub_token(self):
        self.build("auth", 3)
        self.assertEqual(self.open.call_count, len(self.data))
        for call in self.open.call_args_list:
            self.assertEqual(call.args[1].get("Authorization"), "Bearer test-token")

    def test_parallel_files_share_one_rate_limiter(self):
        budget = source.RateLimiter(100_000_000)
        self.enterContext(patch.object(source, "RateLimiter", return_value=budget))
        self.build("limited", 2, max_download_rate=100_000_000)
        self.assertEqual(budget._bytes_read, self.total)

    def test_cli_uses_one_lease_one_budget_and_one_submission(self):
        argv = ["pf", "work", "--once", "-y", "--hashing-threads", "3", "--max-download-rate", "100"]
        self.enterContext(patch.object(sys, "argv", argv))
        self.enterContext(patch.object(user, "YES", False))
        self.enterContext(patch.object(user, "load_key", return_value="key"))
        self.enterContext(patch.object(runner.api, "trackers", return_value=self.trackers))
        self.enterContext(patch.object(proofs, "answer", return_value={}))
        self.enterContext(patch.object(hf_file, "ensure_public_repo"))
        lease = self.enterContext(patch.object(site, "lease", return_value=(200, self.job)))
        self.enterContext(patch.object(site, "renew", return_value=(200, {})))
        self.enterContext(patch.object(site, "release", side_effect=AssertionError("unexpected release")))
        complete = self.enterContext(
            patch.object(site, "complete", return_value=(200, {"ok": True, "status": "approved"}))
        )
        budget = source.RateLimiter(100_000_000)
        limiter = self.enterContext(patch.object(source, "RateLimiter", return_value=budget))
        builder = self.enterContext(patch.object(hybrid, "build_from", wraps=hybrid.build_from))
        cli._main()
        lease.assert_called_once()
        complete.assert_called_once()
        self.assertEqual(complete.call_args.args[1], "job")
        self.assertEqual(builder.call_args.kwargs["threads"], 3)
        limiter.assert_called_once_with(100_000_000)
        self.assertEqual(budget._bytes_read, self.total)

    def test_cli_default_and_invalid_values(self):
        with patch("pirateface.work.run") as run:
            with patch.object(sys, "argv", ["pf", "work"]):
                cli._main()
            self.assertEqual(run.call_args.args[0].hashing_threads, 1)
            for value in ("0", "257", "x"):
                with (
                    patch.object(sys, "argv", ["pf", "work", "--hashing-threads", value]),
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as error,
                ):
                    cli._main()
                self.assertEqual(error.exception.code, 2)
            run.assert_called_once()
