"""Public-boundary tests for pf seed --dual-seed."""

import contextlib
import errno
import hashlib
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import libtorrent as lt

from pirateface import cli, ui
from pirateface._internal import key as key_store
from pirateface.client import api
from pirateface.client.api import endpoints as api_endpoints
from pirateface.client.api import transport as api_transport
from pirateface.seed import clients, dual_seed, hybrid, package, user
from pirateface.seed.clients.common import AlreadyPresent, RecheckStatus
from pirateface.seed.user import SeedError

TRACKERS = ["udp://tracker.pirateface.co:6969/announce"]
REV = "3e22aa0741b856d64e3276538d9822e8550a5c16"
REPO = "Acme/TestModel"
V11_NAME = f"Acme--TestModel@{REV[:12]}"


def _merkle_root(content):
    blocks = [hashlib.sha256(content[i : i + 16384]).digest() for i in range(0, len(content), 16384)]
    if not blocks:
        return None
    size = 1
    while size < len(blocks):
        size *= 2
    layer = blocks + [b"\x00" * 32] * (size - len(blocks))
    while len(layer) > 1:
        layer = [hashlib.sha256(layer[i] + layer[i + 1]).digest() for i in range(0, len(layer), 2)]
    return layer[0]


def _make_torrent(name, file_specs, *, include_bep47_pads=True, bare_pads=False, raw_pads=(), single_layout=False):
    """Build real bencoded .torrent bytes for public-boundary dual-seed tests."""
    plen = 262144
    if single_layout:
        assert len(file_specs) == 1
        content = file_specs[0][1]
        pieces = b"".join(hashlib.sha1(content[i : i + plen]).digest() for i in range(0, len(content), plen))
        info = {b"length": len(content), b"name": name.encode(), b"piece length": plen, b"pieces": pieces}
        raw = lt.bencode({b"announce": TRACKERS[0].encode(), b"info": info})
        _n, v1, v2, _s = package.info(raw)
        return raw, v1, v2

    entries = []
    stream = bytearray()
    tree = {}
    for idx, (rel, content) in enumerate(file_specs, start=1):
        parts = [p.encode() for p in rel.split("/")]
        entries.append({b"length": len(content), b"path": parts})
        stream.extend(content)
        root = _merkle_root(content)
        node = tree
        for part in parts:
            node = node.setdefault(part, {})
        node[b""] = {b"length": len(content), **({b"pieces root": root} if root is not None else {})}
        if include_bep47_pads and len(file_specs) > 1:
            pad = (-len(content)) % plen
            if pad:
                stream.extend(b"\x00" * pad)
                pad_name = f"{pad}".encode() if bare_pads else f"{idx}-{pad}".encode()
                entries.append({b"attr": b"p", b"length": pad, b"path": [b".pad", pad_name]})
    for pad_rel, pad_size in raw_pads:
        entries.append({b"length": pad_size, b"path": [p.encode() for p in pad_rel.split("/")]})
        stream.extend(b"\x00" * pad_size)
    pieces = b"".join(hashlib.sha1(bytes(stream[i : i + plen])).digest() for i in range(0, len(stream), plen))
    info = {b"files": entries, b"name": name.encode(), b"piece length": plen, b"pieces": pieces}
    if not raw_pads:
        info[b"meta version"] = 2
        info[b"file tree"] = tree
    raw = lt.bencode({b"announce": TRACKERS[0].encode(), b"info": info})
    _n, v1, v2, _s = package.info(raw)
    return raw, v1, v2


class _FakeClient:
    name = "qBittorrent"

    def __init__(self, rows, *, recheck_result=RecheckStatus.SEEDING, recheck_exc=None, on_add=None):
        self.rows = [dict(r) for r in rows]
        self.recheck_result = recheck_result
        self.recheck_exc = recheck_exc
        self.on_add = on_add
        self.added = []

    def torrents(self, timeout=30):
        return list(self.rows)

    def trackers(self, _h, timeout=30):
        return list(TRACKERS)

    def find(self, *infohashes):
        wanted = {str(h).casefold() for h in infohashes if h}
        for row in self.rows:
            keys = (row.get("hash", ""), row.get("infohash_v1", ""), row.get("infohash_v2", ""))
            if wanted.intersection(str(k).casefold() for k in keys if k):
                return row
        return None

    def add_paused_and_recheck(self, data, save_dir, v1, timeout=1800):
        if self.on_add:
            self.on_add(data, Path(save_dir), v1)
        if self.recheck_exc is not None:
            raise self.recheck_exc
        self.added.append((data, Path(save_dir), v1))
        if self.recheck_result == RecheckStatus.SEEDING:
            name, new_v1, new_v2, _ = package.info(data)
            self.rows.append(
                {
                    "hash": (new_v2[:40] if new_v2 else new_v1),
                    "infohash_v1": new_v1,
                    "infohash_v2": new_v2 or "",
                    "name": name,
                    "save_path": str(save_dir),
                    "content_path": str(Path(save_dir) / name),
                    "progress": 1.0,
                }
            )
        return self.recheck_result


def _run_captured(*args, **kwargs):
    buf = io.StringIO()
    blocks = []
    with (
        contextlib.redirect_stdout(buf),
        contextlib.redirect_stderr(buf),
        mock.patch.object(ui, "layer_block", side_effect=lambda rows, nxt=None: blocks.append((list(rows), nxt))),
    ):
        dual_seed.run(*args, **kwargs)
    return buf.getvalue(), blocks


class DualSeedTests(unittest.TestCase):
    def test_dry_run_validates_without_touching_disk_or_client_and_queries_v1_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_dir = Path(tmp) / "seeds"
            old_dir = save_dir / "TestModel"
            (old_dir / "sub").mkdir(parents=True)
            f1, f2 = old_dir / "config.json", old_dir / "sub" / "weights.bin"
            f1.write_bytes(b'{"ok": true}\n')
            f2.write_bytes(b"W" * 50000)

            _v10_raw, v10_v1, v10_v2 = _make_torrent(
                "TestModel", [("config.json", f1.read_bytes()), ("sub/weights.bin", f2.read_bytes())]
            )
            v11_raw, v11_v1, _v11_v2 = _make_torrent(
                V11_NAME, [("config.json", f1.read_bytes()), ("sub/weights.bin", f2.read_bytes())], bare_pads=True
            )
            self.assertNotEqual(v10_v2[:40], v10_v1)

            row = {
                "hash": v10_v2[:40],
                "infohash_v1": v10_v1,
                "infohash_v2": v10_v2,
                "name": "TestModel",
                "save_path": str(save_dir),
                "content_path": str(old_dir),
                "progress": 1.0,
            }
            v2_only = {
                "hash": "a" * 40,
                "infohash_v1": "",
                "infohash_v2": "a" * 64,
                "name": "weights.bin",
                "save_path": str(save_dir),
                "progress": 1.0,
            }
            client = _FakeClient([row, v2_only])
            queried = []

            def fake_status(h, timeout=15):
                queried.append(h)
                if h == v10_v1:
                    return {
                        "infohash": v10_v1,
                        "repo": REPO,
                        "status": "approved",
                        "revision": REV,
                        "v11Infohash": v11_v1,
                        "servedSpec": "v1.0",
                    }
                return None

            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client),
                mock.patch.object(api, "torrent_status", side_effect=fake_status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
                mock.patch.object(hybrid, "build_from", side_effect=AssertionError("must not rehash")),
                mock.patch.object(dual_seed, "read_key", return_value=None),
            ):
                out, blocks = _run_captured(dry_run=True)

            self.assertEqual(queried, [v10_v1])
            self.assertEqual(blocks, [([("model", "1 planned, 0 already dual-seeded")], "pf seed --dual-seed")])
            self.assertIn("would hardlink 2 file(s)", out)
            self.assertFalse((save_dir / V11_NAME).exists())
            self.assertEqual(client.added, [])

    def test_mine_dry_run_without_key_fails_without_writing_key_file(self):
        client = _FakeClient([])
        with (
            mock.patch.object(clients, "v2_client_or_fail", return_value=client),
            mock.patch.object(dual_seed, "read_key", return_value=None),
            mock.patch.object(user, "load_key", side_effect=AssertionError("dry-run must not call load_key")),
            self.assertRaisesRegex(SeedError, "PIRATEFACE_KEY"),
        ):
            dual_seed.run(mine=True, dry_run=True)

    def test_hardlinks_payload_and_skips_idempotent_rerun_and_already_present_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_dir = Path(tmp) / "seeds"
            old_dir = save_dir / "TestModel"
            old_dir.mkdir(parents=True)
            (old_dir / "a.bin").write_bytes(b"A" * 1000)
            (old_dir / "b.bin").write_bytes(b"B" * 2000)

            _v10_raw, v10_v1, v10_v2 = _make_torrent("TestModel", [("a.bin", b"A" * 1000), ("b.bin", b"B" * 2000)])
            v11_raw, v11_v1, _ = _make_torrent(
                V11_NAME, [("a.bin", b"A" * 1000), ("b.bin", b"B" * 2000)], bare_pads=True
            )
            row = {
                "hash": v10_v2[:40],
                "infohash_v1": v10_v1,
                "infohash_v2": v10_v2,
                "name": "TestModel",
                "save_path": str(save_dir),
                "content_path": str(old_dir),
                "progress": 1.0,
            }
            client = _FakeClient([row])
            status = {
                "infohash": v10_v1,
                "repo": REPO,
                "status": "approved",
                "revision": REV,
                "v11Infohash": v11_v1,
                "servedSpec": "v1.0",
            }
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", return_value=status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                _out, blocks = _run_captured(dry_run=False)
                self.assertEqual(blocks, [([("model", "1 dual-seeded, 0 already dual-seeded")], None)])
                dest_root = save_dir / V11_NAME
                self.assertTrue(dest_root.is_dir())
                self.assertFalse((dest_root / ".pad").exists())
                for rel in ("a.bin", "b.bin"):
                    s_old, s_new = (old_dir / rel).stat(), (dest_root / rel).stat()
                    self.assertEqual((s_old.st_dev, s_old.st_ino), (s_new.st_dev, s_new.st_ino))
                    self.assertEqual(s_old.st_nlink, 2)
                self.assertIsNotNone(client.find(v10_v1))

                # Rename v1.1 display name and rerun -> idempotent skip, zero re-adds.
                client.rows[-1]["name"] = "renamed-v11"
                client.rows[-1]["content_path"] = str(save_dir / "renamed-v11")
                _out2, blocks2 = _run_captured(dry_run=False)
                self.assertEqual(len(client.added), 1)
                self.assertEqual(blocks2[0][0][0][1], "0 dual-seeded, 2 already dual-seeded")

            # Concurrent AlreadyPresent race at another save_path cleans up newly created hardlinks.
            save_dir2 = Path(tmp) / "seeds2"
            src2 = save_dir2 / "TestModel"
            src2.mkdir(parents=True)
            (src2 / "a.bin").write_bytes(b"A" * 1000)
            (src2 / "b.bin").write_bytes(b"B" * 2000)
            row2 = {**row, "save_path": str(save_dir2), "content_path": str(src2)}
            client_race = _FakeClient([row2], recheck_exc=AlreadyPresent("already elsewhere"))
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client_race),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", return_value=status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                _out3, blocks3 = _run_captured(dry_run=False)
            self.assertEqual(blocks3, [([("model", "0 dual-seeded, 1 already dual-seeded")], None)])
            self.assertFalse((save_dir2 / V11_NAME).exists())

    def test_recheck_failure_and_interrupt_roll_back_hardlinks_and_deduped_non_bep47_pads(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_dir = Path(tmp) / "seeds"
            old_dir = save_dir / "TestModel"
            old_dir.mkdir(parents=True)
            (old_dir / "a.txt").write_bytes(b"hello")

            # Duplicate identical non-BEP-47 .pad entries must deduplicate cleanly.
            v11_raw, v11_v1, _ = _make_torrent(
                V11_NAME,
                [("a.txt", b"hello")],
                include_bep47_pads=False,
                raw_pads=[(".pad/262139", 262139), (".pad/262139", 262139)],
            )
            old_v1 = "2" * 40
            row = {
                "hash": old_v1,
                "infohash_v1": old_v1,
                "infohash_v2": "",
                "name": "TestModel",
                "save_path": str(save_dir),
                "content_path": str(old_dir),
                "progress": 1.0,
            }
            status = {"infohash": old_v1, "repo": REPO, "revision": REV, "v11Infohash": v11_v1}

            # Incomplete recheck -> rolls back hardlink, pad file, and directories.
            client_fail = _FakeClient([row], recheck_result=RecheckStatus.INCOMPLETE)
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client_fail),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", return_value=status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                out, blocks = _run_captured(dry_run=False)
            self.assertIn("failed its recheck", out)
            self.assertEqual(blocks[0][0][1], ("problem", "1"))
            self.assertFalse((save_dir / V11_NAME).exists())
            self.assertTrue((old_dir / "a.txt").exists())

            # KeyboardInterrupt during recheck -> propagates after rolling back disk state.
            client_kb = _FakeClient([row], recheck_exc=KeyboardInterrupt())
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client_kb),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", return_value=status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
                self.assertRaises(KeyboardInterrupt),
            ):
                _run_captured(dry_run=False)
            self.assertFalse((save_dir / V11_NAME).exists())

            # Clean recheck -> deduplicated sparse pad file created at exact size.
            client_ok = _FakeClient([row], recheck_result=RecheckStatus.SEEDING)
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client_ok),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", return_value=status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                _out, blocks = _run_captured(dry_run=False)
            self.assertEqual(blocks, [([("model", "1 dual-seeded, 0 already dual-seeded")], None)])
            pad = save_dir / V11_NAME / ".pad" / "262139"
            self.assertTrue(pad.is_file())
            self.assertEqual(pad.stat().st_size, 262139)

    def test_pad_ftruncate_failure_cleans_up_zero_byte_pad_and_toctou_file_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_dir = Path(tmp) / "seeds"
            old_dir = save_dir / "TestModel"
            old_dir.mkdir(parents=True)
            (old_dir / "a.txt").write_bytes(b"hello")

            v11_raw, v11_v1, _ = _make_torrent(
                V11_NAME, [("a.txt", b"hello")], include_bep47_pads=False, raw_pads=[(".pad/16", 16)]
            )
            old_v1 = "3" * 40
            row = {
                "hash": old_v1,
                "infohash_v1": old_v1,
                "infohash_v2": "",
                "name": "TestModel",
                "save_path": str(save_dir),
                "content_path": str(old_dir),
                "progress": 1.0,
            }
            status = {"infohash": old_v1, "repo": REPO, "revision": REV, "v11Infohash": v11_v1}
            client = _FakeClient([row])

            # 1) Failure during os.ftruncate must remove the newly created 0-byte pad file and dest_root.
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", return_value=status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
                mock.patch("os.ftruncate", side_effect=OSError(errno.ENOSPC, "No space left")),
            ):
                out, _blocks = _run_captured(dry_run=False)
            self.assertIn("could not create pad file", out)
            self.assertFalse((save_dir / V11_NAME).exists())

            # 2) File appearing at dst_pad between planning and creation (TOCTOU) must fail via O_EXCL, untouched.
            pad_path = save_dir / V11_NAME / ".pad" / "16"
            real_hl = Path.hardlink_to

            def plant_toctou(self, target):
                real_hl(self, target)
                pad_path.parent.mkdir(parents=True, exist_ok=True)
                pad_path.write_bytes(b"SECRET_PREEXIST!")

            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", return_value=status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
                mock.patch.object(Path, "hardlink_to", plant_toctou),
            ):
                out, _blocks = _run_captured(dry_run=False)
            self.assertIn("could not create pad file", out)
            self.assertEqual(pad_path.read_bytes(), b"SECRET_PREEXIST!")
            self.assertFalse((save_dir / V11_NAME / "a.txt").exists())

    def test_empty_save_path_and_single_file_v11_layout_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_dir = Path(tmp) / "seeds"
            old_dir = save_dir / "TestModel"
            old_dir.mkdir(parents=True)
            (old_dir / "model.bin").write_bytes(b"M" * 512)

            v11_multi, v11_multi_v1, _ = _make_torrent(V11_NAME, [("model.bin", b"M" * 512)])
            v11_single, v11_single_v1, _ = _make_torrent(V11_NAME, [("model.bin", b"M" * 512)], single_layout=True)

            # Empty save_path must be rejected, never resolving to CWD.
            row_empty = {
                "hash": "4" * 40,
                "infohash_v1": "4" * 40,
                "infohash_v2": "",
                "name": "TestModel",
                "save_path": "",
                "progress": 1.0,
            }
            client_empty = _FakeClient([row_empty])
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client_empty),
                mock.patch.object(dual_seed, "read_key", return_value=None),
                mock.patch.object(
                    api,
                    "torrent_status",
                    return_value={"infohash": "4" * 40, "repo": REPO, "revision": REV, "v11Infohash": v11_multi_v1},
                ),
                mock.patch.object(api, "download", return_value=v11_multi),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                out, blocks = _run_captured(dry_run=True)
            self.assertIn("did not report a save folder", out)
            self.assertEqual(blocks[0][0][1], ("problem", "1"))

            # Single-file-layout v1.1 torrent must be rejected explicitly.
            row_ok = {
                "hash": "5" * 40,
                "infohash_v1": "5" * 40,
                "infohash_v2": "",
                "name": "TestModel",
                "save_path": str(save_dir),
                "content_path": str(old_dir),
                "progress": 1.0,
            }
            client_single = _FakeClient([row_ok])
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client_single),
                mock.patch.object(dual_seed, "read_key", return_value=None),
                mock.patch.object(
                    api,
                    "torrent_status",
                    return_value={"infohash": "5" * 40, "repo": REPO, "revision": REV, "v11Infohash": v11_single_v1},
                ),
                mock.patch.object(api, "download", return_value=v11_single),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                out, blocks = _run_captured(dry_run=True)
            self.assertIn("single-file layout", out)
            self.assertEqual(blocks[0][0][1], ("problem", "1"))

    def test_multi_quant_discovers_renamed_second_quant_and_skips_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_dir = Path(tmp) / "seeds"
            q1_dir = save_dir / "TestModel"
            q2_dir = save_dir / "custom-quant-2"
            q1_dir.mkdir(parents=True)
            q2_dir.mkdir(parents=True)
            (q1_dir / "README.md").write_bytes(b"readme")
            (q1_dir / "q1.gguf").write_bytes(b"1" * 100)
            (q2_dir / "README.md").write_bytes(b"readme")
            (q2_dir / "q2.gguf").write_bytes(b"2" * 100)

            v11_q1, v11_q1_v1, _ = _make_torrent(V11_NAME, [("README.md", b"readme"), ("q1.gguf", b"1" * 100)])
            v11_q2, v11_q2_v1, _ = _make_torrent(V11_NAME, [("README.md", b"readme"), ("q2.gguf", b"2" * 100)])
            h1, h2 = "6" * 40, "7" * 40
            r1 = {
                "hash": h1,
                "infohash_v1": h1,
                "infohash_v2": "",
                "name": "TestModel",
                "save_path": str(save_dir),
                "content_path": str(q1_dir),
                "progress": 1.0,
            }
            r2 = {
                "hash": h2,
                "infohash_v1": h2,
                "infohash_v2": "",
                "name": "custom-quant-2",
                "save_path": str(save_dir),
                "content_path": str(q2_dir),
                "progress": 1.0,
            }
            client = _FakeClient([r1, r2])
            statuses = {
                h1: {"infohash": h1, "repo": REPO, "revision": REV, "v11Infohash": v11_q1_v1},
                h2: {"infohash": h2, "repo": REPO, "revision": REV, "v11Infohash": v11_q2_v1},
            }
            torrents = {
                f"/api/torrents/{v11_q1_v1}.torrent": v11_q1,
                f"/api/torrents/{v11_q2_v1}.torrent": v11_q2,
            }
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", side_effect=lambda h, timeout=15: statuses.get(h)),
                mock.patch.object(api, "download", side_effect=lambda p, key=None: torrents.get(p)),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                _out, blocks = _run_captured(repo=REPO, dry_run=False)

            self.assertEqual(
                blocks, [([("model", "1 dual-seeded, 0 already dual-seeded, 1 skipped (collision)")], None)]
            )
            self.assertEqual((save_dir / V11_NAME / "README.md").stat().st_ino, (q1_dir / "README.md").stat().st_ino)
            self.assertFalse((save_dir / V11_NAME / "q2.gguf").exists())

    def test_cross_filesystem_rejected_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_dir = Path(tmp) / "seeds"
            old_dir = save_dir / "TestModel"
            old_dir.mkdir(parents=True)
            src_a = old_dir / "a.txt"
            src_a.write_bytes(b"hello")
            target_a = src_a.resolve()

            v11_raw, v11_v1, _ = _make_torrent(V11_NAME, [("a.txt", b"hello")])
            h = "8" * 40
            row = {
                "hash": h,
                "infohash_v1": h,
                "infohash_v2": "",
                "name": "TestModel",
                "save_path": str(save_dir),
                "content_path": str(old_dir),
                "progress": 1.0,
            }
            client = _FakeClient([row])
            real_stat = Path.stat

            def fake_stat(self, *args, **kwargs):
                st = real_stat(self, *args, **kwargs)
                if self == target_a:
                    return os.stat_result(
                        (
                            st.st_mode,
                            st.st_ino,
                            st.st_dev + 999,
                            st.st_nlink,
                            st.st_uid,
                            st.st_gid,
                            st.st_size,
                            st.st_atime,
                            st.st_mtime,
                            st.st_ctime,
                        )
                    )
                return st

            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client),
                mock.patch.object(dual_seed, "read_key", return_value=None),
                mock.patch.object(
                    api,
                    "torrent_status",
                    return_value={"infohash": h, "repo": REPO, "revision": REV, "v11Infohash": v11_v1},
                ),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
                mock.patch.object(Path, "stat", fake_stat),
            ):
                out, blocks = _run_captured(dry_run=True)
            self.assertIn("different filesystems", out)
            self.assertEqual(blocks[0][0][1], ("problem", "1"))
            self.assertFalse((save_dir / V11_NAME).exists())

    def test_post_cutover_served_spec_v11_dual_seeds_in_scan_and_single_repo_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_dir = Path(tmp) / "seeds"
            old_dir = save_dir / "TestModel"
            old_dir.mkdir(parents=True)
            (old_dir / "weights.bin").write_bytes(b"W" * 4096)

            _v10_raw, v10_v1, v10_v2 = _make_torrent("TestModel", [("weights.bin", b"W" * 4096)])
            v11_raw, v11_v1, _ = _make_torrent(V11_NAME, [("weights.bin", b"W" * 4096)], bare_pads=True)
            cutover_status = {
                "infohash": v10_v1,
                "repo": REPO,
                "status": "approved",
                "supersededBy": None,
                "revision": REV,
                "v11Infohash": v11_v1,
                "servedSpec": "v1.1",
            }
            base_row = {
                "hash": v10_v2[:40],
                "infohash_v1": v10_v1,
                "infohash_v2": v10_v2,
                "name": "TestModel",
                "save_path": str(save_dir),
                "content_path": str(old_dir),
                "progress": 1.0,
            }

            # 1) Library scan mode dual-seeds a cut-over 1.0 torrent (servedSpec="v1.1" + distinct v11Infohash).
            client_scan = _FakeClient([base_row])
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client_scan),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", return_value=cutover_status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                _out, blocks = _run_captured(dry_run=False)
            self.assertEqual(blocks, [([("model", "1 dual-seeded, 0 already dual-seeded")], None)])
            self.assertEqual(len(client_scan.added), 1)
            self.assertTrue((save_dir / V11_NAME / "weights.bin").exists())

            # 2) Single-repo mode also finds and dual-seeds a cut-over 1.0 torrent.
            save_dir_repo = Path(tmp) / "seeds_repo"
            old_dir_repo = save_dir_repo / "TestModel"
            old_dir_repo.mkdir(parents=True)
            (old_dir_repo / "weights.bin").write_bytes(b"W" * 4096)
            row_repo = {**base_row, "save_path": str(save_dir_repo), "content_path": str(old_dir_repo)}
            client_repo = _FakeClient([row_repo])
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client_repo),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", return_value=cutover_status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                _out, blocks = _run_captured(repo=REPO, dry_run=False)
            self.assertEqual(blocks, [([("model", "1 dual-seeded, 0 already dual-seeded")], None)])
            self.assertEqual(len(client_repo.added), 1)

            # 3) Cut-over 1.0 torrent with supersededBy (no explicit v11Infohash) still plans the v1.1 twin.
            superseded_status = {
                "infohash": v10_v1,
                "repo": REPO,
                "status": "approved",
                "supersededBy": v11_v1,
                "revision": REV,
                "v11Infohash": None,
                "servedSpec": "v1.1",
            }
            save_dir_sup = Path(tmp) / "seeds_sup"
            old_dir_sup = save_dir_sup / "TestModel"
            old_dir_sup.mkdir(parents=True)
            (old_dir_sup / "weights.bin").write_bytes(b"W" * 4096)
            row_sup = {**base_row, "save_path": str(save_dir_sup), "content_path": str(old_dir_sup)}
            client_sup = _FakeClient([row_sup])
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client_sup),
                mock.patch.object(dual_seed, "read_key", return_value=None),
                mock.patch.object(api, "torrent_status", return_value=superseded_status),
                mock.patch.object(api, "download", return_value=v11_raw),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                _out, blocks = _run_captured(repo=REPO, dry_run=True)
            self.assertEqual(blocks, [([("model", "1 planned, 0 already dual-seeded")], f"pf seed --dual-seed {REPO}")])

            # 4) Native v1.1 torrent (no v11Infohash, no supersededBy) renamed in client skips as already v1.1.
            native_row = {
                "hash": v11_v1,
                "infohash_v1": v11_v1,
                "infohash_v2": "",
                "name": "renamed-native-v11",
                "save_path": str(save_dir),
                "content_path": str(save_dir / "renamed-native-v11"),
                "progress": 1.0,
            }
            native_status = {
                "infohash": v11_v1,
                "repo": REPO,
                "status": "approved",
                "supersededBy": None,
                "revision": REV,
                "v11Infohash": None,
                "servedSpec": "v1.1",
            }
            client_native = _FakeClient([native_row])
            with (
                mock.patch.object(clients, "v2_client_or_fail", return_value=client_native),
                mock.patch.object(user, "load_key", return_value="pfct_test"),
                mock.patch.object(api, "torrent_status", return_value=native_status),
                mock.patch.object(api, "download", side_effect=AssertionError("native v1.1 must skip before download")),
                mock.patch.object(api, "trackers", return_value=TRACKERS),
            ):
                _out, blocks = _run_captured(dry_run=False)
            self.assertEqual(blocks, [([("model", "0 dual-seeded, 1 already dual-seeded")], None)])
            self.assertEqual(client_native.added, [])

    def test_license_gated_download_sends_authorization_same_origin_and_strips_cross_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_dir = Path(tmp) / "seeds"
            old_dir = save_dir / "TestModel"
            old_dir.mkdir(parents=True)
            (old_dir / "weights.bin").write_bytes(b"G" * 2048)

            v10_raw, v10_v1, v10_v2 = _make_torrent("TestModel", [("weights.bin", b"G" * 2048)])
            v11_raw, v11_v1, _ = _make_torrent(V11_NAME, [("weights.bin", b"G" * 2048)], bare_pads=True)
            expected_auth = "Bearer pfct_gated_key"
            site_requests = []
            cross_requests = []

            class _SiteHandler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format, *args):
                    pass

                def _send(self, code, body, ctype="application/octet-stream"):
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    auth = self.headers.get("Authorization")
                    site_requests.append((self.path, auth))
                    if self.path == f"/api/torrents/{v10_v1}":
                        payload = json.dumps(
                            {
                                "infohash": v10_v1,
                                "repo": REPO,
                                "status": "approved",
                                "supersededBy": None,
                                "revision": REV,
                                "v11Infohash": v11_v1,
                                "servedSpec": "v1.1",
                            }
                        ).encode()
                        return self._send(200, payload, "application/json")
                    if self.path == "/api/trackers":
                        return self._send(200, (TRACKERS[0] + "\n").encode(), "text/plain")
                    if self.path in (f"/api/torrents/{v11_v1}.torrent", f"/api/torrents/{v10_v1}.torrent"):
                        if auth != expected_auth:
                            return self._send(401, b'{"error":"key required"}', "application/json")
                        body = v11_raw if self.path.endswith(f"{v11_v1}.torrent") else v10_raw
                        return self._send(200, body, "application/x-bittorrent")
                    return self._send(404, b"not found", "text/plain")

            class _CrossOriginHandler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format, *args):
                    pass

                def do_GET(self):
                    cross_requests.append((self.path, self.headers.get("Authorization")))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-bittorrent")
                    self.send_header("Content-Length", str(len(v11_raw)))
                    self.end_headers()
                    self.wfile.write(v11_raw)

            site_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SiteHandler)
            cross_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CrossOriginHandler)
            site_srv.daemon_threads = True
            cross_srv.daemon_threads = True
            t_site = threading.Thread(target=site_srv.serve_forever, daemon=True)
            t_cross = threading.Thread(target=cross_srv.serve_forever, daemon=True)
            t_site.start()
            t_cross.start()
            try:
                site_url = f"http://127.0.0.1:{site_srv.server_address[1]}"
                cross_url = f"http://127.0.0.1:{cross_srv.server_address[1]}"
                # Rename torrent display name and omit content_path so _source_root also downloads the 1.0 .torrent.
                row = {
                    "hash": v10_v2[:40],
                    "infohash_v1": v10_v1,
                    "infohash_v2": v10_v2,
                    "name": "renamed-10-display",
                    "save_path": str(save_dir),
                    "progress": 1.0,
                }
                client = _FakeClient([row])
                clean_env = {k: v for k, v in os.environ.items() if k != "PIRATEFACE_KEY"}
                with (
                    mock.patch.dict(os.environ, clean_env, clear=True),
                    mock.patch.object(key_store, "KEY_FILE", Path(tmp) / "no-such-key"),
                    mock.patch.object(api_transport, "API", site_url),
                    mock.patch.object(api_endpoints, "API", site_url),
                    mock.patch.object(dual_seed, "API", site_url),
                    mock.patch.object(clients, "v2_client_or_fail", return_value=client),
                    mock.patch.object(user, "load_key", return_value="pfct_gated_key"),
                ):
                    _out, blocks = _run_captured(repo=REPO, dry_run=False)
                    self.assertEqual(blocks, [([("model", "1 dual-seeded, 0 already dual-seeded")], None)])
                    self.assertEqual(len(client.added), 1)
                    self.assertIn((f"/api/torrents/{v11_v1}.torrent", expected_auth), site_requests)
                    self.assertIn((f"/api/torrents/{v10_v1}.torrent", expected_auth), site_requests)

                    # Cross-origin URL must strip Authorization even when an explicit key is passed.
                    got_cross = api.download(f"{cross_url}/evil.torrent", key="pfct_gated_key")
                    self.assertEqual(got_cross, v11_raw)
                    self.assertEqual(cross_requests, [("/evil.torrent", None)])

                    # Same-origin api.download() without explicit key falls back to PIRATEFACE_KEY.
                    with mock.patch.dict(os.environ, {"PIRATEFACE_KEY": "pfct_gated_key"}):
                        got_env = api.download(f"/api/torrents/{v11_v1}.torrent")
                    self.assertEqual(got_env, v11_raw)
            finally:
                site_srv.shutdown()
                site_srv.server_close()
                cross_srv.shutdown()
                cross_srv.server_close()
                t_site.join(timeout=2)
                t_cross.join(timeout=2)

    def test_cli_flag_validations(self):
        cases = [
            (["seed", "--dry-run"], "--dry-run needs --dual-seed"),
            (["seed", "--dual-seed", "badrepo"], "author/model"),
            (["seed", "--dual-seed", "acme/model", "--mine"], "--mine must not be combined"),
            (["seed", "--dual-seed", "--upgrade"], "can't be combined"),
            (["seed", "--dual-seed", "--comfyui", "/tmp"], "can't be combined"),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv), mock.patch.object(sys, "argv", ["pf", *argv]):
                with self.assertRaises(SystemExit) as caught:
                    cli._main()
                self.assertIn(expected, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
