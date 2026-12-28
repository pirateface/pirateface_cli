"""pf seed and pf smart-seed expose pf work's local status and JSON event output. All checkpoints are temporary."""

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pirateface import cli, config
from pirateface.fleet import account, builder, heartbeat, plan, runner
from pirateface.seed import command, user
from pirateface.work import checkpoint, control, hf_file, site

MODEL = {"a": b"a" * 200_000, "b": b"b" * 200_000}
COMMANDS = ("seed", "smart-seed")


class CliCase(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.enterContext(mock.patch.object(checkpoint, "STATE_FILE", self.directory / "work-lease.json"))

    def run_cli(self, *argv, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["pf", *argv]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                code = cli.main()
            except SystemExit as stop:
                code = stop.code
        self.assertEqual(code if code is not None else 0, expected)
        return out.getvalue(), err.getvalue()


class FlagValidation(CliCase):
    def assert_rejected(self, *argv, contains=None):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["pf", *argv]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            self.assertRaises(SystemExit) as stop,
        ):
            cli.main()
        self.assertNotEqual(stop.exception.code, 0)
        self.assertEqual(out.getvalue(), "")
        message = str(stop.exception.code)
        if contains is not None:
            self.assertIn(contains, message)
        return message

    def test_status_conflicts_are_rejected_on_both_commands(self):
        conflicts = (
            ("--budget", "1G"),
            ("--build",),
            ("--log-json",),
            ("--max-size", "1"),
            ("--dir", "seed-dir"),
            ("--stats-dir", "stats-dir"),
            ("--max-down", "1"),
            ("--max-up", "1"),
            ("--unrecorded", "keep"),
            ("--connections", "2"),
            ("--client", "internal"),
            ("--max-account-copies", "1"),
            ("--file-size-gb", "1:2"),
            ("--avoid-author", "someone"),
            ("--hashing-threads", "2"),
        )
        for cmd in COMMANDS:
            for flags in conflicts:
                with self.subTest(cmd=cmd, flags=flags):
                    self.assert_rejected(cmd, "--status", *flags, contains="--status cannot be used with")
        seed_modes = (
            ("--hf-cache",),
            ("--from-cache",),
            ("--comfyui", "comfy"),
            ("--update-per-file",),
            ("--upgrade",),
            ("--dual-seed",),
            ("--update-trackers",),
            ("--dry-run",),
            ("--revision", "main"),
            ("--include-key-files",),
            ("--accept-terms", "terms"),
            ("--mine",),
            ("--limit", "1"),
            ("--max-ram-gb", "1"),
        )
        for flags in (("org/model",), ("org/model", "folder"), *seed_modes):
            with self.subTest(seed_flags=flags):
                self.assert_rejected("seed", "--status", *flags, contains="--status cannot be used with")

    def test_json_requires_status(self):
        for cmd in COMMANDS:
            with self.subTest(cmd=cmd):
                self.assert_rejected(cmd, "--json", contains="--json requires --status")
            with self.subTest(cmd=cmd, flags="build"):
                self.assert_rejected(cmd, "--build", "--json", contains="--json requires --status")

    def test_log_json_requires_build(self):
        for cmd in COMMANDS:
            for flags in (("--log-json",), ("--budget", "1G", "--log-json")):
                with self.subTest(cmd=cmd, flags=flags):
                    self.assert_rejected(cmd, *flags, contains="--log-json requires --build")


class StatusOutput(CliCase):
    def test_status_matches_pf_work_without_the_deprecation_notice(self):
        with control.running("box") as worker:
            worker.publish("hashing", "org/model")
            worker.progress(1, 4)
            worker.publish("hashing", "org/model")
            work_out, work_err = self.run_cli("work", "--status")
            self.assertIn("deprecated", work_err)
            self.assertIn("box  running  hashing  org/model  25.0%", work_out)
            for cmd in COMMANDS:
                with self.subTest(cmd=cmd):
                    out, err = self.run_cli(cmd, "--status")
                    self.assertEqual(out, work_out)
                    self.assertEqual(err, "")
                    self.assertNotIn("deprecated", out + err)

    def test_status_name_and_json(self):
        with control.running("box") as worker:
            worker.publish("retrying", "org/model", delay=30, error="unreachable", status=503)
            for cmd in COMMANDS:
                with self.subTest(cmd=cmd):
                    out, err = self.run_cli(cmd, "--status", "--name", "box", "--json")
                    self.assertEqual(err, "")
                    data = json.loads(out)
                    self.assertEqual(data["schema"], 1)
                    (row,) = data["lanes"]
                    self.assertEqual((row["name"], row["active"], row["phase"]), ("box", True, "retrying"))
                    self.assertEqual((row["repo"], row["http_status"], row["retry_seconds"]), ("org/model", 503, 30))
                    out, err = self.run_cli(cmd, "--status", "--name", "other")
                    self.assertEqual((out, err), ("No local workers.\n", ""))


class BuildLogJson(CliCase):
    def setUp(self):
        super().setUp()
        root = self.directory
        self.waits = 0
        real_wait = builder.Builder.wait

        def wait(running, seconds, **kwargs):
            self.waits += 1
            if self.waits == 1:
                real_wait(running, 0.05, **kwargs)
            raise KeyboardInterrupt

        for target, name, value in (
            (config, "CACHE_DIR", str(root / "cache")),
            (runner, "POLL_SECONDS", 0.05),
            (user, "YES", True),
            (command, "run", mock.Mock(return_value="another mode ran")),
            (site, "request", self.site),
            (hf_file, "Download", self.hugging_face),
            (hf_file, "ensure_public_repo", mock.Mock()),
            (heartbeat, "send", mock.Mock()),
            (heartbeat, "start", mock.Mock()),
            (account, "start", mock.Mock()),
            (account, "_get_session", mock.Mock()),
            (builder.api, "trackers", lambda key: ["https://t.invalid/a"]),
            (builder.Builder, "wait", wait),
            (plan, "fetch", mock.Mock(return_value=plan.Plan(1 << 30, 0, (), ()))),
        ):
            self.enterContext(mock.patch.object(target, name, value))
        self.enterContext(
            mock.patch.dict(os.environ, {"PIRATEFACE_KEY": "pfct_" + "0" * 32, "PF_NO_BLOCK_PROOFS": "1"})
        )
        self.jobs = ["org/model"]
        self.submitted = []

    def site(self, path, key, body, timeout=120):
        if path == "/api/work/complete":
            self.submitted.append(body["leaseId"])
            return 200, {"ok": True, "status": "approved"}
        if "leaseId" in body:
            return 200, {"ok": True}
        if not self.jobs:
            return 204, None
        repo = self.jobs.pop()
        files = [{"path": p, "size": len(d), "sha256": hashlib.sha256(d).hexdigest()} for p, d in MODEL.items()]
        return 200, {"repoId": repo, "revision": "abc123", "leaseId": f"lease of {repo}", "files": files}

    def hugging_face(self, url, headers, path, offset, size, connections):
        return (chunk for chunk in [MODEL[path][offset:]])

    def check_build_log_json(self, cmd):
        out, err = self.run_cli(cmd, "--build", "--name", "w", "--log-json", expected=130)
        self.assertEqual(self.submitted, ["lease of org/model"])
        self.assertIn("[pirateface] smart-seed: --build is on", err)
        lines = out.splitlines()
        self.assertGreater(len(lines), 0)
        events = [json.loads(line) for line in lines]
        for event in events:
            self.assertEqual(event["schema"], 1)
        self.assertEqual(events[-1]["phase"], "listed")
        self.assertEqual(events[-1]["name"], "w")
        for text in ("[pirateface]", "deprecated", "Drained"):
            self.assertNotIn(text, out)

    def test_seed_build_log_json_writes_only_events_to_stdout(self):
        self.check_build_log_json("seed")

    def test_smart_seed_build_log_json_writes_only_events_to_stdout(self):
        self.check_build_log_json("smart-seed")


if __name__ == "__main__":
    unittest.main()
