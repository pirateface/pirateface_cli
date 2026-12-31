"""#419: a .torrent without `piece layers` made libtorrent build the hash trees of every file, wanted or not."""

import contextlib
import ctypes
import hashlib
import itertools
import os
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface.client import alerts
from pirateface.fleet import hash_trees
from tests.fleet.local_site import LocalSite, listening_session

PIECE = 16 << 20
UNWANTED = 32  # files of 8 GiB; the hash tree of each takes 32 MiB
FEWER = 16  # enough of them to be added again before every hash is known
WANTED = os.urandom(12 << 20)
OFF = dict.fromkeys(("enable_dht", "enable_lsd", "enable_upnp", "enable_natpmp"), False) | {
    "listen_interfaces": "127.0.0.1:0"
}


def _root(hashes):
    while len(hashes) > 1:
        hashes = [hashlib.sha256(a + b).digest() for a, b in zip(hashes[::2], hashes[1::2], strict=True)]
    return hashes[0]


def _torrent(folder=b"m", wanted=WANTED, unwanted=UNWANTED):
    """(info, piece layers) of a hybrid torrent of 256 GiB by default, of which only model.bin exists anywhere."""
    tree, layers, files, pieces = (
        {},
        {},
        [],
        os.urandom(20 * 512 * unwanted) + hashlib.sha1(wanted, usedforsecurity=False).digest(),
    )
    for number in range(unwanted):
        name, hashes = b"big-%02d.bin" % number, [os.urandom(32) for _ in range(512)]
        layers[_root(hashes)] = b"".join(hashes)
        tree[name] = {b"": {b"length": 512 * PIECE, b"pieces root": _root(hashes)}}
        files.append({b"length": 512 * PIECE, b"path": [name]})
    blocks = [hashlib.sha256(wanted[i : i + 16384]).digest() for i in range(0, len(wanted), 16384)]
    blocks += [bytes(32)] * (2 ** (len(blocks) - 1).bit_length() - len(blocks))
    tree[b"model.bin"] = {b"": {b"length": len(wanted), b"pieces root": _root(blocks)}}
    files.append({b"length": len(wanted), b"path": [b"model.bin"]})
    info = {b"file tree": tree, b"files": files, b"meta version": 2, b"name": folder, b"piece length": PIECE}
    return info | {b"pieces": pieces}, layers


def _anonymous(pid):
    """MiB of memory a process has for itself."""
    status = Path(f"/proc/{pid}/status").read_text()
    return int(status.split("RssAnon:")[1].split()[0]) >> 10


class HashMemoryTests(unittest.TestCase):
    def offer(self, unwanted):
        """A site with a torrent of model.bin and this many other files, and a peer that has it."""
        self.site = LocalSite(self, {})
        info, layers = _torrent(unwanted=unwanted)
        full = lt.torrent_info(lt.bencode({b"info": info, b"piece layers": layers}))
        self.infohash = str(full.info_hashes().v1)
        self.bare = self.site.torrents[f"/api/torrents/{self.infohash}.torrent"] = lt.bencode({b"info": info})
        listing = [{"path": "model.bin", "size_bytes": len(WANTED), "seeders": 1}]
        self.site.models.append({"repo_id": "org/model", "infohash": self.infohash, "files": listing})
        (self.site.root / "peer" / "m").mkdir(parents=True)
        (self.site.root / "peer" / "m" / "model.bin").write_bytes(WANTED)
        self.peer = listening_session(OFF)
        self.addCleanup(self.close)
        params = lt.add_torrent_params()
        params.ti, params.save_path, params.upload_limit = full, str(self.site.root / "peer"), 2 << 20
        params.flags = lt.torrent_flags.seed_mode | lt.torrent_flags.no_verify_files
        self.peer.add_torrent(params)
        self.site.peers[full.info_hashes().v2.to_bytes()[:20]] = self.peer.listen_port()

    def close(self):
        del self.peer

    def lift_the_limit(self):
        """Once every hash is known, only the bytes of model.bin are left to wait for."""
        for torrent in self.peer.get_torrents():
            torrent.set_upload_limit(-1)

    @unittest.skipUnless(Path("/proc/self/status").exists(), "reads the memory of a process from /proc")
    def test_files_nobody_asked_for_cost_little_memory(self):
        self.offer(UNWANTED)
        self.assertLess(self.seed(3), 800)  # 1024 MiB of trees, were they all kept

    @contextlib.contextmanager
    def learning(self, limit, cache):
        """model.bin's torrent without `piece layers`, open in this process, once every hash is known.
        Yields (session, handle, the libtorrent handle it had first)."""
        session = lt.session(OFF)
        params = lt.add_torrent_params()
        params.ti, params.save_path = lt.torrent_info(self.bare), str(self.site.root / "leech")
        params.flags |= lt.torrent_flags.default_dont_download
        with mock.patch.multiple(
            hash_trees, LIMIT=limit, QUIET_SECONDS=2, CACHE_DIR=cache, _get_session=lambda: session
        ):
            alerts.start_pump(session, debug=False)
            self.addCleanup(alerts.stop_pump)
            handle = hash_trees.add(params)
            handle.prioritize_files([0] * FEWER + [4])
            handle.add_tracker({"url": "http://127.0.0.1:9/announce", "tier": 1})
            handles, first, deadline = {self.infohash: handle}, handle.raw, time.monotonic() + 90
            hash_trees.watch(handles)
            while not handle.complete:
                self.assertLess(time.monotonic(), deadline)
                if not handle.status().num_peers:
                    handle.connect_peer(("127.0.0.1", self.peer.listen_port()), 0, 0x80)  # 0x80: speaks v2
                time.sleep(0.05)
            self.lift_the_limit()
            yield session, handle, first
            handles.clear()
            hash_trees.remove(handle)

    def test_a_torrent_added_again_keeps_what_it_had(self):
        self.offer(FEWER)
        with self.learning(128 << 20, self.site.root / "cache") as (session, handle, first):
            self.assertNotEqual(handle.raw, first)
            self.assertEqual(handle.get_file_priorities(), [0] * FEWER + [4])
            self.assertEqual([t["url"] for t in handle.trackers()], ["http://127.0.0.1:9/announce"])
            self.assertLess(handle.download_limit(), 1)  # not held back any more
            again = lt.bdecode(hash_trees.with_layers(self.bare, self.infohash))
            self.assertEqual(len(again[b"piece layers"]), FEWER)
            deadline = time.monotonic() + 60
            # Not from 0 again. libtorrent counts up once a second, so the end of the download may come first.
            while not handle.status().is_finished or handle.status().all_time_download < len(WANTED) // 2:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            alerts.flush_to_disk(handle)
            self.assertEqual((self.site.root / "leech" / "m" / "model.bin").read_bytes(), WANTED)
            for flags in 0, 0x80:  # a v1 peer, a v2 peer
                self.assertEqual(self.download(session.listen_port(), self.bare, flags), WANTED)

    def test_one_that_knows_its_hashes_after_the_wait_is_not_held_back(self):
        self.offer(FEWER)
        with self.learning(128 << 20, self.site.root / "cache") as (_, handle, _):
            hash_trees.look_for_peers(handle)
            self.assertLess(handle.download_limit(), 1)

    def test_trees_go_when_the_hashes_cannot_be_saved(self):
        self.offer(FEWER)
        (self.site.root / "file").write_bytes(b"")
        with self.learning(1 << 40, self.site.root / "file") as (_, handle, _):
            trees = lt.bdecode(alerts.resume_data(handle))[b"trees"][:FEWER]
            self.assertLessEqual(max(len(tree[b"hashes"]) for tree in trees), 512 * 32)  # a whole tree has 1023 more

    def test_trees_that_peers_make_libtorrent_build_are_told_from_other_traffic(self):
        self.offer(FEWER)
        grew, answers = hash_trees._trees_grew, []

        def spy(handle):
            answers.append(grew(handle))
            return answers[-1]

        with (
            mock.patch.object(hash_trees, "_trees_grew", spy),
            self.learning(1 << 40, self.site.root / "cache") as (_, handle, _),
        ):
            self.assertIn(True, answers)
            grew(handle)
            self.assertFalse(grew(handle))  # nothing new since

    def test_requests_of_another_torrent_do_not_hold_back_a_web_seed(self):
        self.site = LocalSite(self, {"org/model": {"model.bin": WANTED}})
        info, _ = _torrent(b"model-0")
        session, params, asked = lt.session(OFF), lt.add_torrent_params(), itertools.count(1)
        params.ti = lt.torrent_info(lt.bencode({b"info": info, b"url-list": f"{self.site.url}/web/".encode()}))
        params.save_path = str(self.site.root / "leech")
        params.flags |= lt.torrent_flags.default_dont_download
        with (
            mock.patch.object(hash_trees, "_get_session", lambda: session),
            mock.patch.object(alerts, "hash_requests", lambda _: next(asked)),
        ):
            handle = hash_trees.add(params)
            handle.prioritize_files([0] * UNWANTED + [4])
            handles, deadline = {"infohash": handle}, time.monotonic() + 30
            hash_trees.watch(handles)
            while handle.rate or not handle.status().is_finished:  # it starts held back, for a second
                self.assertLess(time.monotonic(), deadline)
                self.assertFalse(handle.asked)
                time.sleep(0.05)
            handles.clear()
            hash_trees.remove(handle)

    def download(self, port, torrent, flags):
        """model.bin, as another client gets it from a port of this machine."""
        client, folder = listening_session(OFF), self.site.root / f"client-{flags}"
        params = lt.add_torrent_params()
        params.ti, params.save_path = lt.torrent_info(torrent), str(folder)
        params.flags |= lt.torrent_flags.default_dont_download
        handle, deadline = client.add_torrent(params), time.monotonic() + 30
        handle.prioritize_files([0] * FEWER + [4])
        while handle.status().total_wanted_done != len(WANTED):
            self.assertLess(time.monotonic(), deadline)
            if not handle.status().num_peers:
                handle.connect_peer(("127.0.0.1", port), 0, flags)
            time.sleep(0.05)
        client.remove_torrent(handle)
        del client  # waits for the disk
        return (folder / "m" / "model.bin").read_bytes()

    def seed(self, seconds):
        """Run pf seed --budget until model.bin is there and for that many seconds: the most memory it had, in MiB."""
        started, most, arrived = time.monotonic(), 0, None
        # Below LIMIT the last trees go once no more came for this long.
        quiet = "from pirateface.fleet import hash_trees; hash_trees.QUIET_SECONDS = 2"
        pf = self.site.pf_seed(tracker=True, setup=quiet)
        try:
            while not arrived or time.monotonic() - arrived < seconds:
                self.assertIsNone(pf.poll())
                self.assertLess(time.monotonic() - started, 90)
                if Path(f"/proc/{pf.pid}").exists():
                    most = max(most, _anonymous(pf.pid))
                if not arrived and any(
                    p.read_bytes() == WANTED for p in self.site.root.glob("**/m/model.bin") if "peer" not in p.parts
                ):
                    arrived = time.monotonic()
                if any(self.site.root.glob("cache/**/piece-layers/*")):
                    self.lift_the_limit()
                time.sleep(0.05)
        finally:
            pf.kill()
            self.output = pf.communicate()[0].decode()
        return most


class WhatCountsAsHashes(unittest.TestCase):
    """The guard, with a libtorrent that reports what the test says."""

    def setUp(self):
        info, _ = _torrent()
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(lt.bencode({b"info": info}))
        self.status = SimpleNamespace(
            has_metadata=True, state=lt.torrent_status.downloading, total_download=0, total_payload_download=0
        )
        self.asked = self.memory = 0  # requests for hashes, bytes the process has
        self.swap = mock.Mock(return_value=0)
        session = mock.Mock()
        self.raw = session.add_torrent.return_value
        self.raw.status.side_effect = lambda *_: self.status
        for target, name, value in (
            (hash_trees, "_get_session", lambda: session),
            (hash_trees, "_memory", lambda: self.memory),
            (hash_trees, "_swap", self.swap),
            (alerts, "hash_requests", lambda _: self.asked),
        ):
            self.enterContext(mock.patch.object(target, name, value, create=True))
        self.handle = hash_trees.add(params)
        handles = {"infohash": self.handle}
        self.at_first = params.download_limit
        hash_trees.watch(handles)
        self.addCleanup(handles.clear)

    def wait(self, condition, seconds):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.02)
        return condition()

    def test_hashes_after_a_web_seed_download_are_seen(self):
        self.status.total_download = self.status.total_payload_download = 2 << 30  # no overhead worth mentioning
        time.sleep(0.5)
        self.asked, self.memory = 64, 1 << 30
        self.status.total_download += UNWANTED * 16384
        self.assertTrue(self.wait(lambda: self.swap.called, 3))

    def test_its_turn_lasts_while_trees_are_built_and_ends_when_peers_send_no_hashes(self):
        self.enterContext(mock.patch.object(hash_trees, "QUIET_SECONDS", 1))
        self.handle.take_turn()
        for _ in range(20):
            self.asked, self.memory = self.asked + 1, self.memory + (32 << 20)
            self.status.total_download += 16384
            time.sleep(0.1)
        self.assertTrue(self.handle.learning())
        for _ in range(20):  # asked, and refused
            self.asked += 1
            time.sleep(0.1)
        self.assertFalse(self.handle.learning())

    def limit(self):
        return ([self.at_first] + [call.args[0] for call in self.raw.set_download_limit.call_args_list])[-1]

    def test_a_torrent_whose_peers_have_no_hashes_gets_full_speed_soon(self):
        self.assertTrue(self.wait(lambda: self.limit() < 1, 2))

    def connect(self, kind, trees=0):
        """What the torrent is connected to, and how many files libtorrent has hash trees of."""
        ti = self.handle.raw.torrent_file.return_value = lt.torrent_info(lt.bencode({b"info": _torrent()[0]}))
        self.raw.get_peer_info.return_value = [SimpleNamespace(connection_type=kind)]
        self.trees = trees

        def resume_data(*_, **__):
            known = [bytes(64 if i < self.trees else 32) for i in range(ti.num_files())]
            return lt.bencode({b"trees": [{b"hashes": hashes} for hashes in known]})

        self.enterContext(mock.patch.object(alerts, "resume_data", resume_data))

    def busy(self, seconds):
        """Other torrents ask for hashes and fill buffers, and this one receives a little that is not payload."""
        limits = []
        for _ in range(int(seconds * 10)):
            self.asked, self.memory = self.asked + 1, self.memory + (20 << 20)
            self.status.total_download += 16384
            time.sleep(0.1)
            limits.append(self.limit())
        return limits

    def test_a_web_seed_is_not_held_back_for_the_requests_of_other_torrents(self):
        self.enterContext(mock.patch.object(hash_trees, "QUIET_SECONDS", 1))
        self.connect(lt.peer_info.web_seed)
        self.handle.take_turn()
        self.assertTrue(self.wait(lambda: self.limit() < 1, 2))
        self.assertLess(max(self.busy(2)), 1)
        self.assertFalse(self.handle.asked)
        self.assertFalse(self.handle.learning())
        self.swap.assert_not_called()

    def test_a_peer_that_sends_no_hashes_does_not_prolong_the_turn(self):
        self.enterContext(mock.patch.object(hash_trees, "QUIET_SECONDS", 1))
        slow_down = self.enterContext(mock.patch.object(self.handle, "slow_down", wraps=self.handle.slow_down))
        self.connect(lt.peer_info.standard_bittorrent)
        self.handle.patience = 600
        self.handle.take_turn()
        self.busy(2)
        self.assertTrue(self.handle.asked)
        slow_down.assert_not_called()
        self.assertFalse(self.handle.learning())

    def test_a_peer_that_makes_trees_grow_slows_it_down(self):
        self.connect(lt.peer_info.standard_bittorrent)
        self.wait(lambda: self.limit() < 1, 2)
        self.trees = 1
        self.busy(0.5)
        self.assertEqual(self.limit(), self.handle.slowest())

    def test_other_traffic_does_not_slow_a_torrent_down(self):
        for _ in range(20):  # what downloaders ask for while pf uploads
            self.status.total_download += 100_000
            time.sleep(0.1)
        self.assertLess(self.limit(), 1)


def _known_tree(size, piece_length):
    """A resume `trees` entry for a file whose piece hashes libtorrent knows completely."""
    leaves = 1
    while leaves * 16384 < size:
        leaves *= 2
    pieces = -(-size // piece_length)
    first = leaves * 16384 // piece_length - 1
    bits = leaves - 1 + -(-size // 16384)
    return {b"mask": b"\xff" * -(-bits // 8), b"hashes": b"\xab" * ((first + pieces) * 32)}


class InlineThread:
    """Stands in for threading.Thread, running the target at once on the calling thread."""

    def __init__(self, target, daemon=False):
        self.target = target

    def start(self):
        self.target()


class RestoreTests(unittest.TestCase):
    """The site gets a complete torrent's piece layers back once, off the calling thread, without failing the swap."""

    def setUp(self):
        hash_trees.RESTORE_ATTEMPTED.clear()
        self.addCleanup(hash_trees.RESTORE_ATTEMPTED.clear)
        self.enterContext(mock.patch.object(hash_trees, "_restore_delay", lambda: 0))
        self.enterContext(mock.patch.object(hash_trees.threading, "Thread", InlineThread))
        self.enterContext(mock.patch.object(hash_trees, "write_bytes"))
        self.enterContext(mock.patch.object(hash_trees.user, "read_key", return_value="pfct_test"))
        self.restore = self.enterContext(mock.patch.object(hash_trees.api, "restore", return_value=(200, {})))

    def swap(self, unwanted, infohash="infohash"):
        """Swap a torrent whose big file's hashes are all known; returns (handle, info, expected layers)."""
        info, _ = _torrent(unwanted=unwanted)
        ti = lt.torrent_info(lt.bencode({b"info": info}))
        files = ti.files().num_files()
        trees = [_known_tree(512 * PIECE, PIECE)] + [{b"hashes": bytes(32)}] * (files - 1)
        raw = mock.Mock()
        raw.torrent_file.return_value = ti
        raw.get_file_priorities.return_value = [4] * files
        raw.file_progress.return_value = [0] * files
        handle = SimpleNamespace(raw=raw, lock=threading.RLock(), complete=False, received=0, rate=0, unfinished=False)
        with mock.patch.object(alerts, "resume_data", lambda *_, **__: lt.bencode({b"trees": trees})):
            spare = hash_trees._swap(infohash, handle, quiet=False)
        layers = {ti.files().root(i).to_bytes(): b"\xab" * (512 * 32) for i in range(files) if i == 0}
        return handle, info, spare, layers

    def test_a_complete_torrent_is_posted_with_its_piece_layers(self):
        handle, info, spare, layers = self.swap(1)
        self.assertEqual((spare, handle.complete), (0, True))
        torrent = lt.bencode({b"info": info, b"piece layers": layers})
        self.restore.assert_called_once_with("pfct_test", torrent)
        self.assertIn("infohash", hash_trees.RESTORE_ATTEMPTED)

    def test_an_infohash_is_posted_at_most_once(self):
        self.swap(1)
        self.swap(1)
        self.restore.assert_called_once()

    def test_no_key_skips_the_post(self):
        with mock.patch.object(hash_trees.user, "read_key", return_value=None):
            self.swap(1)
        self.restore.assert_not_called()
        self.assertNotIn("infohash", hash_trees.RESTORE_ATTEMPTED)

    def test_a_torrent_over_three_megabytes_is_not_posted(self):
        hash_trees._request_restore("ok", b"x" * 3_000_000)
        self.restore.assert_called_once()
        self.restore.reset_mock()
        hash_trees._request_restore("too big", b"x" * 3_000_001)
        self.restore.assert_not_called()
        self.assertNotIn("too big", hash_trees.RESTORE_ATTEMPTED)

    def test_a_complete_torrent_without_layers_is_not_posted(self):
        handle, _, _, _ = self.swap(0)
        self.assertTrue(handle.complete)
        self.restore.assert_not_called()

    def test_a_failed_post_does_not_affect_the_swap(self):
        self.restore.side_effect = RuntimeError("site down")
        handle, _, spare, _ = self.swap(1)
        self.assertEqual((spare, handle.complete), (0, True))
        self.assertFalse(handle.unfinished)


class MemoryOfTheProcess(unittest.TestCase):
    def test_it_grows_and_shrinks_with_what_the_process_holds(self):
        before = hash_trees._memory()
        self.assertGreater(before, 0)
        block = bytearray(os.urandom(1) * (200 << 20))
        self.assertGreater(hash_trees._memory() - before, 150 << 20)
        del block
        self.assertLess(hash_trees._memory() - before, 50 << 20)

    def test_a_system_that_does_not_say_gives_0(self):
        no_library = mock.patch.object(ctypes, "CDLL", side_effect=OSError)
        with mock.patch.object(hash_trees.sys, "platform", "darwin"), no_library:
            self.assertEqual(hash_trees._memory(), 0)
