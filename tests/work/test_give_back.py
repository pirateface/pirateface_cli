"""pf work gives a job back when Hugging Face does not deliver it, and never costs the job an attempt for that."""

import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from pirateface.work import checkpoint, hf_file, runner, state
from pirateface.work.errors import SourceUnreachable, WorkUnreachable
from pirateface.work.runner import jobs

LEASE = "0b7c2d31-9f4e-4a1b-8c6d-5e2f1a0b9c8d"
JOB = {"repoId": "org/m", "revision": "abc", "leaseId": LEASE, "files": [{"path": "a.bin", "size": 100}]}
WITH_REASON = {"leaseId": LEASE, "release": True, "releaseReason": "source_unreachable"}


class Stop(Exception):
    pass


class GiveBack(unittest.TestCase):
    def setUp(self):
        folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(checkpoint, "STATE_FILE", folder / "work-lease.json"))
        self.enterContext(mock.patch.dict(os.environ, {"PIRATEFACE_KEY": "pfct_" + "0" * 32}))
        self.public = self.enterContext(mock.patch.object(hf_file, "ensure_public_repo"))
        self.released, self.answers, self.leases = [], [(200, {"leaseId": LEASE, "released": True})], [JOB]
        self.args = SimpleNamespace(
            name="t", once=False, idle=7, max_size=None, max_download_rate=None, connections=1, hashing_threads=1
        )
        self.args.clear_progress, self.args.yes = False, True

    def post(self, path, key, body, timeout=120):
        if body.get("release"):
            self.released.append(body)
            return self.answers.pop(0)
        if "leaseId" in body:
            return 200, {"ok": True}
        return (200, self.leases.pop(0)) if self.leases else (204, None)

    def rounds(self, *rounds):
        """Run one failing build for each entry: the bytes its checkpoint covers afterwards, or an error. Returns the
        pauses, what was printed, and in which build the job was given back."""
        seen, rounds, given_back = [], list(rounds), []

        def build(*args, **kwargs):
            entry = rounds.pop(0)
            if isinstance(entry, Exception):
                raise entry
            files = [{"path": "a.bin", "size": entry}] if entry else []
            checkpoint.save_files(JOB, 16384, True, files, "t")
            raise SourceUnreachable("could not read a.bin from Hugging Face")

        def sleep(seconds):
            seen.append(seconds)
            if self.released and not given_back:
                given_back.append(len(seen))
            if not rounds:
                raise Stop

        out = io.StringIO()
        with (
            mock.patch.object(jobs.build, "build", build),
            mock.patch.object(checkpoint, "load_progress", return_value=([], None)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
            self.assertRaises(Stop),
        ):
            runner.run(self.args, post=self.post, sleep=sleep, trackers_of=lambda key: [])
        return seen, out.getvalue(), given_back

    def test_three_rounds_without_new_saved_progress_give_the_job_back(self):
        pauses, out, given_back = self.rounds(0, 0, 0)
        self.assertEqual((self.released, given_back, pauses), ([WITH_REASON], [3], [30, 60, 120]))
        self.assertIn("Gave org/m back. Taking the next job in about 120 s.", out)
        self.assertIsNone(state.load("t"))
        self.assertTrue(checkpoint.files_path("t").exists())  # the hashes stay for the same job

    def test_progress_that_was_lost_again_does_not_count(self):
        self.assertEqual(self.rounds(50, 30, 50, 20)[2], [4])

    def test_new_saved_progress_starts_the_count_again(self):
        self.assertEqual(self.rounds(0, 0, 10, 10, 20, 20, 20)[2], [])
        self.assertEqual(self.released, [])

    def test_files_saved_after_a_gap_are_progress(self):
        checkpoint.save_files(JOB, 16384, True, [], "t")
        saved = json.loads(checkpoint.files_path("t").read_text())
        checkpoint.files_path("t").write_text(json.dumps({**saved, "files": [{"size": 5}], "later": [{"size": 7}]}))
        self.assertEqual(checkpoint.saved_bytes("t"), 12)

    def test_an_outage_of_the_site_neither_counts_nor_resets(self):
        self.assertEqual(self.rounds(0, 0, WorkUnreachable("the site is down"), 0)[2], [4])

    def test_a_job_the_site_does_not_take_back_goes_on(self):
        self.answers = [(0, None), (400, {"error": "unknown reason"}), (200, {"released": True})]
        _pauses, out, _ = self.rounds(0, 0, 0, 0, 0)
        self.assertEqual(self.released, [WITH_REASON] * 3)
        self.assertEqual(out.count("Gave org/m back"), 1)

    def test_a_job_that_was_sent_is_never_given_back(self):
        state.save(JOB, "t", submission="a" * 40)
        self.rounds(0, 0, 0, 0)
        self.assertEqual(self.released, [])
        self.assertEqual(state.load("t")["submission"], "a" * 40)

    def test_a_public_check_without_an_answer_names_the_reason_and_a_refused_one_does_not(self):
        for error, body in (
            (SourceUnreachable("no answer"), WITH_REASON),
            (WorkUnreachable("HTTP 404", status=404), {"leaseId": LEASE, "release": True}),
        ):
            with self.subTest(error=error):
                self.released, self.leases, self.answers = [], [JOB], [(200, {"released": True})]
                self.public.side_effect = error

                def once(seconds):
                    raise Stop

                quiet = contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO())
                with quiet[0], quiet[1], self.assertRaises(Stop):
                    runner.run(self.args, post=self.post, sleep=once, trackers_of=lambda key: [])
                self.assertEqual(self.released, [body])


if __name__ == "__main__":
    unittest.main()
