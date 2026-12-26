"""A rate snapshot that cannot read one handle must not drop the Smart Seeding heartbeat.

The /seed row is the POST. send() used to build that POST inside the same suppress that
caught the snapshot, so one handle whose file progress could not be indexed cancelled the
check-in and the row expired while seeding continued.

    uv run --frozen python -m unittest tests.fleet.test_heartbeat_survives -v

The cases go through heartbeat.send and RateSnapshot. The HTTP transport and the torrent
handles are stubs. What a mistake in this file costs: the board dropping a node that is
still seeding, or one bad handle hiding the rates of every other torrent.
"""

import contextlib
import io
import json
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from pirateface.fleet import heartbeat, rates
from pirateface.fleet.store import HeldFile


def _entry(infohash, path="x.bin", file_root=""):
    return HeldFile(
        path=path,
        file_root=file_root,
        infohash=infohash,
        repo_id="org/Name",
        torrent_name="Name",
        size_bytes=4,
    )


class _Answer:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b"{}"


class _Status:
    upload_rate = 1000
    download_rate = 400


class _Files:
    def file_size(self, index):
        return 100


class _Torrent:
    def files(self):
        return _Files()


class _Good:
    def status(self):
        return _Status()

    def torrent_file(self):
        return _Torrent()

    def file_progress(self, flag):
        return [100]


class _BadStatus(_Status):
    download_rate = 9999


class _Short:
    """file_progress is shorter than the file index, so indexing it raises."""

    def status(self):
        return _BadStatus()

    def torrent_file(self):
        return _Torrent()

    def file_progress(self, flag):
        return []


class SnapshotSurvivesTests(unittest.TestCase):
    def test_send_posts_the_pledge_when_the_snapshot_raises(self):
        sent = {}

        def request(url, timeout, method, headers, data):
            sent["url"] = url
            sent["data"] = data
            return _Answer()

        def boom(entries):
            raise RuntimeError("file progress")

        infohash = "a" * 40
        with (
            mock.patch.object(heartbeat, "read_key", return_value=None),
            mock.patch.object(heartbeat, "request", request),
        ):
            heartbeat.send(74 * 1024**4, [_entry(infohash)], live=boom, node_id="1" * 32)
        self.assertIn("/api/smart-seed/heartbeat", sent["url"])
        body = json.loads(sent["data"])
        self.assertEqual(body["pledged_bytes"], 74 * 1024**4)
        self.assertEqual(body["active_file_roots"], [infohash])
        self.assertEqual(body["file_rates"][0]["upload_bps"], 0)
        self.assertEqual(body["file_rates"][0]["progress"], 1.0)
        self.assertEqual(body["node_id"], "1" * 32)

    def test_one_unreadable_handle_leaves_the_other_in_the_snapshot(self):
        good = "a" * 40
        bad = "b" * 40
        snap = rates.RateSnapshot({good: _Good(), bad: _Short()})
        with mock.patch.object(rates, "_file_index", return_value=0):
            file_rates, progress, download_bps, pending = snap([_entry(good, "good.bin"), _entry(bad, "bad.bin")])
        self.assertEqual(file_rates[(good, "good.bin")], (1000, 0))
        self.assertEqual(progress[(good, "good.bin")], 1.0)
        self.assertNotIn((bad, "bad.bin"), file_rates)
        self.assertEqual(download_bps, 400)
        self.assertEqual(pending, [])


class CompactBodyTests(unittest.TestCase):
    def test_compact_json_keeps_every_file_rates_entry(self):
        sent = {}

        def request(url, timeout, method, headers, data):
            sent["data"] = data
            return _Answer()

        held = "1" * 40
        idle = "2" * 40
        pending = "3" * 40
        held_root = "a" * 64
        pending_root = "b" * 64
        live = (
            {(held, "held.bin"): (1200, 340)},
            {(held, "held.bin"): 0.5},
            340,
            [SimpleNamespace(path="pending.bin", file_root=pending_root, infohash=pending)],
        )
        entries = [_entry(held, "held.bin", held_root), _entry(idle, "idle.bin")]
        with (
            mock.patch.object(heartbeat, "read_key", return_value=None),
            mock.patch.object(heartbeat, "request", request),
        ):
            heartbeat.send(1024, entries, live=lambda _entries: live)

        data = sent["data"]
        self.assertNotIn(b": ", data)
        self.assertNotIn(b", ", data)
        body = json.loads(data)
        self.assertEqual(data, json.dumps(body, separators=(",", ":")).encode())
        self.assertEqual(
            body["file_rates"],
            [
                {"file_root": held_root, "upload_bps": 1200, "download_bps": 340, "progress": 0.5},
                {"file_root": idle, "upload_bps": 0, "download_bps": 0, "progress": 1.0},
                {"file_root": pending_root, "upload_bps": 0, "download_bps": 0, "progress": 0.0},
            ],
        )


class RefusedHeartbeatTests(unittest.TestCase):
    def setUp(self):
        heartbeat._last_refused_status = None

    def test_http_error_logs_once_and_again_after_success_or_status_change(self):
        outcomes = [413, 413, "ok", 413, 500]
        bodies = []
        entry = _entry("a" * 40)

        def request(url, timeout, method, headers, data):
            bodies.append(data)
            outcome = outcomes[len(bodies) - 1]
            if outcome == "ok":
                return _Answer()
            raise urllib.error.HTTPError(url, outcome, "refused", None, None)

        def beat():
            output = io.StringIO()
            with (
                mock.patch.object(heartbeat, "read_key", return_value=None),
                mock.patch.object(heartbeat, "request", request),
                contextlib.redirect_stderr(output),
            ):
                heartbeat.send(1024, [entry])
            return output.getvalue().splitlines()

        first = beat()
        self.assertEqual(first, [f"[pirateface] smart-seed: heartbeat refused (HTTP 413, {len(bodies[0])} bytes)"])
        self.assertEqual(beat(), [])
        self.assertEqual(beat(), [])
        self.assertEqual(beat(), [f"[pirateface] smart-seed: heartbeat refused (HTTP 413, {len(bodies[3])} bytes)"])
        self.assertEqual(beat(), [f"[pirateface] smart-seed: heartbeat refused (HTTP 500, {len(bodies[4])} bytes)"])


if __name__ == "__main__":
    unittest.main()
