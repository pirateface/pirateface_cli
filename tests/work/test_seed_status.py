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
from types import SimpleNamespace
from unittest import mock

from pirateface import cli, config, smart_seed_status
from pirateface.fleet import account, builder, heartbeat, plan, runner
from pirateface.fleet.stats import reporting
from pirateface.fleet.store import HeldFile, Store, file_path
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


def _handle(upload, download, peers):
    return mock.Mock(
        status=mock.Mock(
            return_value=SimpleNamespace(
                all_time_upload=0,
                all_time_download=0,
                upload_payload_rate=upload,
                download_payload_rate=download,
                num_peers=peers,
            )
        )
    )


def _snapshot_data(name, run_id="a" * 32, **overrides):
    data = {
        "name": name,
        "run_id": run_id,
        "phase": "waiting",
        "budget_bytes": 1000,
        "held_bytes": 400,
        "torrents": 1,
        "peers": 2,
        "upload_Bps": 0,
        "download_Bps": 0,
        "updated_at": 1,
    }
    data.update(overrides)
    return data


class SmartSeedStatus(CliCase):
    def held(self, fleet, size=1234):
        entry = HeldFile(
            path="model.bin",
            file_root="b" * 64,
            infohash="a" * 40,
            repo_id="org/model",
            torrent_name="model",
            size_bytes=size,
        )
        path = file_path(fleet, entry)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        return Store(fleet, [entry])

    def test_snapshot_is_written_refreshed_and_kept_when_stopped(self):
        fleet = self.directory / "fleet"
        held = self.held(fleet)
        handles = {"a": _handle(9, 4, 2), "b": _handle(5, 1, 3)}
        path = self.directory / "fleet-status-node.json"
        with reporting(None, fleet, handles, budget=10000, name="node", held=held) as stats:
            data = json.loads(path.read_text())
            self.assertEqual(
                set(data),
                {
                    "name",
                    "run_id",
                    "phase",
                    "budget_bytes",
                    "held_bytes",
                    "torrents",
                    "peers",
                    "upload_Bps",
                    "download_Bps",
                    "updated_at",
                },
            )
            self.assertEqual(
                (
                    data["name"],
                    data["phase"],
                    data["budget_bytes"],
                    data["held_bytes"],
                    data["torrents"],
                    data["peers"],
                    data["upload_Bps"],
                    data["download_Bps"],
                ),
                ("node", "starting", 10000, 1234, 2, 5, 14, 5),
            )
            self.assertRegex(data["run_id"], r"^[0-9a-f]{32}$")
            self.assertRegex(data["phase"], r"^[a-z_]+$")
            self.assertIsInstance(data["updated_at"], int)
            live = self.directory / f"fleet-live-{data['run_id']}.lock"
            self.assertTrue(live.exists())
            out, err = self.run_cli("seed", "--status", "--json")
            self.assertEqual(err, "")
            (row,) = json.loads(out)["seeders"]
            self.assertTrue(row["active"])
            self.assertEqual(row["name"], "node")
            self.assertNotIn("run_id", row)
            stats.phase("waiting")
            self.assertEqual(json.loads(path.read_text())["phase"], "waiting")
            handles["a"].status.return_value.upload_payload_rate = 11
            stats.refresh_status()
            refreshed = json.loads(path.read_text())
            self.assertEqual((refreshed["phase"], refreshed["upload_Bps"]), ("waiting", 16))
        self.assertFalse(live.exists())
        self.assertTrue(path.exists())
        out, _ = self.run_cli("seed", "--status", "--json")
        (row,) = json.loads(out)["seeders"]
        self.assertFalse(row["active"])
        self.assertEqual(row["phase"], "waiting")

    def test_stale_lock_and_corrupt_snapshots_are_ignored(self):
        (self.directory / "fleet-status.json").write_text(json.dumps(_snapshot_data(None, "b" * 32)))
        (self.directory / f"fleet-live-{'b' * 32}.lock").write_bytes(b"")
        (self.directory / "fleet-status-broken.json").write_text("{")
        (self.directory / "fleet-status-dir.json").mkdir()
        corrupt = {
            "fleet-status-missing.json": {"name": "missing"},
            "fleet-status-extra.json": _snapshot_data("extra", extra=True),
            "fleet-status-runid.json": _snapshot_data("runid", run_id="not-hex"),
            "fleet-status-phase.json": _snapshot_data("phase", phase="Bad Phase"),
            "fleet-status-bool.json": _snapshot_data("bool", torrents=True),
            "fleet-status-negative.json": _snapshot_data("negative", peers=-1),
            "fleet-status-float.json": _snapshot_data("float", held_bytes=1.5),
            "fleet-status-mismatch.json": _snapshot_data("other-name"),
        }
        for filename, data in corrupt.items():
            (self.directory / filename).write_text(json.dumps(data))
        out, err = self.run_cli("seed", "--status", "--json")
        self.assertEqual(err, "")
        data = json.loads(out)
        self.assertEqual(data["lanes"], [])
        (row,) = data["seeders"]
        self.assertIsNone(row["name"])
        self.assertFalse(row["active"])
        self.assertEqual(row["phase"], "waiting")
        for cmd in COMMANDS:
            with self.subTest(cmd=cmd):
                out, err = self.run_cli(cmd, "--status")
                self.assertEqual(err, "")
                self.assertEqual(out, "(unnamed)  stopped  waiting  0.4 kB/1.0 kB  1 torrent  2 peers\n")

    def test_status_write_errors_do_not_stop_the_seeder(self):
        fleet = self.directory / "fleet"
        err = io.StringIO()
        with (
            mock.patch.object(checkpoint, "_write", side_effect=OSError("disk full")),
            contextlib.redirect_stderr(err),
            reporting(None, fleet, {}, budget=100, name="node", held=SimpleNamespace(entries=[])) as stats,
        ):
            stats.phase("waiting")
            stats.begin_plan(0)
            stats.failed(OSError("fetch"))
        self.assertIn("could not save local status", err.getvalue())

    def test_combined_status_lists_nodes_and_keeps_work_status_unchanged(self):
        (self.directory / "fleet-status.json").write_text(json.dumps(_snapshot_data(None, "b" * 32)))
        (self.directory / "fleet-status-other.json").write_text(json.dumps(_snapshot_data("other", "c" * 32)))
        with (
            control.running("box") as worker,
            smart_seed_status.Snapshot("node", 1 << 30, lambda: 1 << 20) as seeder,
        ):
            worker.publish("hashing", "org/model")
            seeder.write(
                "waiting",
                {"torrents": [{}], "peers": 2, "upload_Bps": 0, "download_Bps": 1_500_000},
            )
            work_out, work_err = self.run_cli("work", "--status")
            self.assertIn("deprecated", work_err)
            work_json = json.loads(self.run_cli("work", "--status", "--json")[0])
            self.assertEqual(set(work_json), {"schema", "lanes"})
            self.assertNotIn("seeders", work_json)
            for cmd in COMMANDS:
                with self.subTest(cmd=cmd):
                    out, err = self.run_cli(cmd, "--status")
                    self.assertEqual(err, "")
                    lines = out.splitlines()
                    self.assertEqual(lines[0], work_out.strip())
                    self.assertEqual(
                        lines[1],
                        "node  running  waiting  1.0 MB/1.1 GB  1 torrent  2 peers  down 1.5 MB/s",
                    )
                    self.assertEqual(len(lines), 4)
                    out, err = self.run_cli(cmd, "--status", "--json")
                    self.assertEqual(err, "")
                    data = json.loads(out)
                    self.assertEqual(set(data), {"schema", "lanes", "seeders"})
                    self.assertEqual(data["lanes"], work_json["lanes"])
                    seeders = {row["name"]: row for row in data["seeders"]}
                    self.assertEqual(set(seeders), {None, "node", "other"})
                    self.assertTrue(seeders["node"]["active"])
                    self.assertFalse(seeders[None]["active"])
                    self.assertFalse(seeders["other"]["active"])
                    for row in data["seeders"]:
                        self.assertNotIn("run_id", row)
                    out, _ = self.run_cli(cmd, "--status", "--name", "box", "--json")
                    data = json.loads(out)
                    self.assertEqual((len(data["lanes"]), data["seeders"]), (1, []))
                    out, _ = self.run_cli(cmd, "--status", "--name", "node", "--json")
                    data = json.loads(out)
                    self.assertEqual(data["lanes"], [])
                    (row,) = data["seeders"]
                    self.assertEqual((row["name"], row["active"]), ("node", True))
                    out, _ = self.run_cli(cmd, "--status", "--name", "other")
                    self.assertIn("other  stopped  waiting", out)
                    out, _ = self.run_cli(cmd, "--status", "--name", "missing", "--json")
                    self.assertEqual(json.loads(out), {"schema": 1, "lanes": [], "seeders": []})
                    out, _ = self.run_cli(cmd, "--status", "--name", "node")
                    self.assertEqual(
                        out,
                        "node  running  waiting  1.0 MB/1.1 GB  1 torrent  2 peers  down 1.5 MB/s\n",
                    )
            out, _ = self.run_cli("work", "--status", "--name", "node")
            self.assertEqual(out, "No local workers.\n")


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
