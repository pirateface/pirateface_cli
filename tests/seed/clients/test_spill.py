"""Unit tests for the spill Unix-socket torrent client backend."""

import base64
import contextlib
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pirateface.seed.clients import AlreadyPresent, LoginRefused, Spill


class _FakeSpillDaemon:
    """Minimal line-delimited JSON-over-AF_UNIX mock matching spill >= 0.8.4 control protocol."""

    def __init__(self, handler):
        self._handler = handler
        self.calls = []
        self._tmpdir = tempfile.TemporaryDirectory()
        self.socket_path = Path(self._tmpdir.name) / "spill.sock"
        self._env = mock.patch.dict(os.environ, {"SPILL_SOCKET": str(self.socket_path)})
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.socket_path))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                buf = bytearray()
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                if not buf:
                    continue
                req = json.loads(buf.split(b"\n", 1)[0].decode())
                self.calls.append(req)
                reply = self._handler(req)
                conn.sendall(json.dumps(reply).encode() + b"\n")

    def close(self):
        self._env.stop()
        self._stop.set()
        with contextlib.suppress(OSError):
            self._sock.close()
        self._thread.join(timeout=2)
        self._tmpdir.cleanup()

    def __enter__(self):
        self._env.start()
        return self

    def __exit__(self, *exc):
        self.close()


def _ok(data):
    return {"code": 0, "data": data, "error": None}


def _err(code, message):
    return {"code": code, "data": None, "error": message}


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "spill uses Unix domain sockets")
class SpillClientTests(unittest.TestCase):
    def test_minimum_version_enforced(self):
        for old in ("0.7.6", "0.8.3", "dev"):
            with (
                self.subTest(version=old),
                _FakeSpillDaemon(lambda _req, v=old: _ok({"version": v})),
                self.assertRaisesRegex(LoginRefused, "0.8.4"),
            ):
                Spill()

        for valid in ("0.8.4", "v0.9.0-rc.1"):
            with (
                self.subTest(version=valid),
                _FakeSpillDaemon(lambda _req, v=valid: _ok({"version": v})),
            ):
                self.assertEqual(Spill().name, "spill")

    def test_torrents_clamps_incomplete_progress_and_indexes_hashes(self):
        v1 = "11" * 20
        v2 = "22" * 32
        rows = [
            {
                "id": "tid-incomplete",
                "v1": v1,
                "v2": v2,
                "name": "model-a",
                "output_dir": "/tmp/out",
                "state": "downloading",
                "completed": False,
                "total_bytes": 100,
                "verified_bytes": 100,
                "wanted_bytes": 100,
                "wanted_verified_bytes": 90,
            },
            {
                "id": "tid-done",
                "v1": "33" * 20,
                "name": "model-b",
                "output_dir": "/tmp/out",
                "state": "seeding",
                "completed": True,
                "total_bytes": 100,
                "verified_bytes": 100,
            },
        ]

        def handler(req):
            if req["op"] == "health":
                return _ok({"version": "0.8.4"})
            if req["op"] == "list":
                return _ok({"torrents": rows})
            raise AssertionError(req)

        with _FakeSpillDaemon(handler):
            client = Spill()
            seen_timeouts = []
            real_socket = socket.socket

            class _ObservedSocket(real_socket):
                def settimeout(self, value):
                    seen_timeouts.append(value)
                    super().settimeout(5.0 if value == 0.001 else value)

            # timeout=0.0 clamps to 0.001s in Spill.rpc; verify the clamp without racing a 1 ms socket wakeup.
            with mock.patch.object(socket, "socket", _ObservedSocket):
                entries = client.torrents(timeout=0.0)
            self.assertEqual(seen_timeouts, [0.001])
            self.assertEqual(len(entries), 2)
            self.assertLess(entries[0]["progress"], 1)
            self.assertEqual(entries[0]["amount_left"], 10)
            self.assertEqual(entries[0]["size"], 100)
            self.assertEqual(entries[0]["total_size"], 100)
            self.assertEqual(entries[1]["progress"], 1)
            self.assertEqual(entries[1]["amount_left"], 0)
            self.assertEqual(client.find(v1.upper())["hash"], "tid-incomplete")
            self.assertTrue(client.has(v2.upper()))
            self.assertFalse(client.has("ff" * 20))
            self.assertEqual(
                client.all_infohashes(),
                {"tid-incomplete", v1, v2, "tid-done", "33" * 20},
            )

    def test_add_and_add_magnet_resolve_relative_output_dir(self):
        def handler(req):
            if req["op"] == "health":
                return _ok({"version": "0.8.4"})
            if req["op"] == "add":
                return _ok({"id": "tid-1"})
            raise AssertionError(req)

        with _FakeSpillDaemon(handler) as daemon:
            client = Spill()
            ids = client.add(b"metainfo-bytes", Path("relative/path"))
            client.add_magnet("magnet:?xt=urn:btih:" + "a" * 40, "other/rel")

        self.assertEqual(ids, ["tid-1"])
        add_calls = [c for c in daemon.calls if c["op"] == "add"]
        self.assertEqual(len(add_calls), 2)
        for call in add_calls:
            self.assertTrue(Path(call["output_dir"]).is_absolute(), call["output_dir"])
            self.assertEqual(call["settings"], {"announce_all_tiers": True})

    def test_add_magnets_skips_duplicates_and_raises_other_errors(self):
        seen = set()

        def handler(req):
            if req["op"] == "health":
                return _ok({"version": "0.8.4"})
            if req["op"] == "add":
                magnet = req["magnet"]
                if magnet == "bad":
                    return _err(2, "invalid magnet URI")
                if magnet in seen:
                    return _err(2, "torrent already exists")
                seen.add(magnet)
                return _ok({"id": magnet})
            raise AssertionError(req)

        with _FakeSpillDaemon(handler):
            client = Spill()
            client.add_magnets(["m1", "m1", "m2"])
            self.assertEqual(seen, {"m1", "m2"})
            with self.assertRaisesRegex(RuntimeError, "invalid magnet"):
                client.add_magnets(["bad"])

    def test_add_paused_and_recheck_handles_queued_failure_and_success(self):
        scenarios = [
            # Failed recheck stays in state="queued" with last_error set: must exit immediately.
            ({"state": "queued", "completed": False, "last_error": "piece hash mismatch"}, "incomplete", False),
            # Completed clean recheck transitions to paused + completed=True: must resume.
            ({"state": "paused", "completed": True, "last_error": None}, "seeding", True),
        ]
        for get_row, expected_status, expect_resume in scenarios:
            with self.subTest(expected_status=expected_status):

                def handler(req, row=get_row):
                    op = req["op"]
                    if op == "health":
                        return _ok({"version": "0.8.4"})
                    if op == "list":
                        return _ok({"torrents": []})
                    if op == "add":
                        return _ok({"id": "t1"})
                    if op in ("recheck", "resume", "remove"):
                        return _ok({"id": "t1"})
                    if op == "get":
                        return _ok(row)
                    raise AssertionError(req)

                with _FakeSpillDaemon(handler) as daemon:
                    status = Spill().add_paused_and_recheck(b"torrent", "/tmp/dir", "1" * 40, timeout=5)
                self.assertEqual(status, expected_status)
                ops = [c["op"] for c in daemon.calls]
                self.assertEqual("resume" in ops, expect_resume)
                self.assertEqual("remove" in ops, not expect_resume)
                if not expect_resume:
                    remove_call = next(c for c in daemon.calls if c["op"] == "remove")
                    self.assertFalse(remove_call["delete_payload"])

    def test_add_paused_and_recheck_keeps_preexisting_torrent_without_adding_or_removing(self):
        v1 = "1" * 40
        existing = [
            {"id": "existing-tid", "v1": v1, "name": "model", "output_dir": "/seeds/original", "completed": True}
        ]

        def handler(req):
            if req["op"] == "health":
                return _ok({"version": "0.8.4"})
            if req["op"] == "list":
                return _ok({"torrents": existing})
            raise AssertionError(f"unexpected op {req}")

        with _FakeSpillDaemon(handler) as daemon, self.assertRaises(AlreadyPresent) as caught:
            Spill().add_paused_and_recheck(b"torrent", "/seeds/dest", v1, timeout=5)
        self.assertIn("/seeds/original", str(caught.exception))
        ops = [c["op"] for c in daemon.calls]
        self.assertNotIn("add", ops)
        self.assertNotIn("remove", ops)

    def test_add_paused_and_recheck_keeps_torrent_on_concurrent_duplicate_add_race(self):
        v1 = "2" * 40
        rows = []

        def handler(req):
            op = req["op"]
            if op == "health":
                return _ok({"version": "0.8.4"})
            if op == "list":
                return _ok({"torrents": list(rows)})
            if op == "add":
                rows.append(
                    {"id": "race-tid", "v1": v1, "name": "model", "output_dir": "/seeds/other", "completed": True}
                )
                return _err(2, "torrent already exists")
            raise AssertionError(f"unexpected op {req}")

        with _FakeSpillDaemon(handler) as daemon, self.assertRaises(AlreadyPresent) as caught:
            Spill().add_paused_and_recheck(b"torrent", "/seeds/dest", v1, timeout=5)
        self.assertIn("/seeds/other", str(caught.exception))
        ops = [c["op"] for c in daemon.calls]
        self.assertIn("add", ops)
        self.assertNotIn("remove", ops)

    def test_add_paused_and_recheck_removes_added_torrent_on_keyboard_interrupt(self):
        v1 = "3" * 40

        def handler(req):
            op = req["op"]
            if op == "health":
                return _ok({"version": "0.8.4"})
            if op == "list":
                return _ok({"torrents": []})
            if op == "add":
                return _ok({"id": "new-tid"})
            if op in ("recheck", "remove"):
                return _ok({"id": "new-tid"})
            raise AssertionError(f"unexpected op {req}")

        with _FakeSpillDaemon(handler) as daemon:
            client = Spill()
            real_rpc = client.rpc

            def interrupt_on_get(payload, timeout=30):
                if payload.get("op") == "get":
                    raise KeyboardInterrupt
                return real_rpc(payload, timeout=timeout)

            with mock.patch.object(client, "rpc", side_effect=interrupt_on_get), self.assertRaises(KeyboardInterrupt):
                client.add_paused_and_recheck(b"torrent", "/seeds/dest", v1, timeout=5)

        removes = [c for c in daemon.calls if c["op"] == "remove"]
        self.assertEqual(len(removes), 1)
        self.assertEqual(removes[0]["id"], "new-tid")
        self.assertFalse(removes[0]["delete_payload"])

    def test_update_trackers_single_list_and_enables_announce_all_tiers(self):
        pf_tracker = "https://tracker.pirateface.co/announce"
        old_keyed = "https://tracker.pirateface.co:6970/deadbeef/announce"
        mine = "https://tracker.pirateface.co:6970/cafebabe/announce"
        rows = [
            {
                "id": "needs-mine",
                "tracker_tiers": [[pf_tracker], [old_keyed]],
                "settings": {"announce_all_tiers": False},
                "private": False,
            },
            {
                "id": "has-mine-no-all-tiers",
                "tracker_tiers": [[pf_tracker], [mine]],
                "settings": {"announce_all_tiers": False},
                "private": False,
            },
            {
                "id": "private-pf",
                "tracker_tiers": [[pf_tracker]],
                "settings": {"announce_all_tiers": False},
                "private": True,
            },
            {
                "id": "other",
                "tracker_tiers": [["https://example.org/announce"]],
                "settings": {"announce_all_tiers": False},
                "private": False,
            },
        ]

        def handler(req):
            if req["op"] == "health":
                return _ok({"version": "0.8.4"})
            if req["op"] == "list":
                return _ok({"torrents": rows})
            if req["op"] == "set":
                return _ok({})
            raise AssertionError(f"unexpected op {req}")

        with _FakeSpillDaemon(handler) as daemon:
            added, current, skipped, extra = Spill().update_trackers(mine)

        self.assertEqual((added, current, skipped), (2, 1, 1))
        self.assertIn("1 existing torrent", extra)
        # No redundant `get` RPCs — single `list` + `set` calls only.
        self.assertNotIn("get", [c["op"] for c in daemon.calls])
        sets = {c["id"]: c["values"] for c in daemon.calls if c["op"] == "set"}
        self.assertEqual(
            sets["needs-mine"],
            {"tracker_tiers": [[pf_tracker], [mine]], "announce_all_tiers": True},
        )
        self.assertEqual(sets["has-mine-no-all-tiers"], {"announce_all_tiers": True})
        self.assertEqual(sets["private-pf"], {"tracker_tiers": [[pf_tracker], [mine]]})

    def test_torrents_named_export_add_tracker_and_revive(self):
        raw_torrent = b"d4:infod4:name3:fooee"
        pf_tracker = "https://tracker.pirateface.co/announce"
        keyed = "https://tracker.pirateface.co:6970/abcd/announce"

        def handler(req):
            op = req["op"]
            if op == "health":
                return _ok({"version": "0.8.4"})
            if op == "list":
                return _ok(
                    {
                        "torrents": [
                            {
                                "id": "t1",
                                "v1": "aa" * 20,
                                "v2": "bb" * 32,
                                "name": "idx",
                                "output_dir": "/data/idx",
                                "tracker_tiers": [[pf_tracker]],
                                "last_error": "missing file",
                            },
                            {
                                "id": "t2",
                                "v1": "cc" * 20,
                                "name": "healthy",
                                "output_dir": "/data/healthy",
                                "tracker_tiers": [[pf_tracker]],
                                "last_error": None,
                            },
                        ]
                    }
                )
            if op == "files":
                return _ok(
                    {
                        "files": [
                            {"path": "idx/shard.txt", "padding": False},
                            {"path": ".pad/123", "padding": True},
                        ]
                    }
                )
            if op == "export":
                return _ok({"id": "t1", "metainfo": base64.b64encode(raw_torrent).decode()})
            if op == "get":
                if req["id"] == "t1":
                    return _ok(
                        {
                            "id": "t1",
                            "private": True,
                            "tracker_tiers": [[pf_tracker]],
                            "settings": {"announce_all_tiers": False},
                        }
                    )
                return _ok(
                    {
                        "id": "t2",
                        "private": False,
                        "tracker_tiers": [[pf_tracker]],
                        "settings": {"announce_all_tiers": False},
                    }
                )
            if op in ("set", "resume"):
                return _ok({})
            raise AssertionError(req)

        with _FakeSpillDaemon(handler) as daemon:
            client = Spill()
            named = client.torrents_named("idx")
            self.assertEqual(named, [("/data/idx", [pf_tracker], ["idx/shard.txt"])])
            self.assertEqual(client.export("t1"), raw_torrent)
            client.add_tracker("t1", keyed)
            client.add_tracker("t2", keyed)
            self.assertTrue(client.revive("aa" * 20))
            self.assertFalse(client.revive("cc" * 20))

        sets = {c["id"]: c["values"] for c in daemon.calls if c["op"] == "set"}
        self.assertEqual(sets["t1"], {"tracker_tiers": [[pf_tracker], [keyed]]})
        self.assertEqual(sets["t2"], {"tracker_tiers": [[pf_tracker], [keyed]], "announce_all_tiers": True})
        resumes = [c["id"] for c in daemon.calls if c["op"] == "resume"]
        self.assertEqual(resumes, ["t1"])


if __name__ == "__main__":
    unittest.main()
