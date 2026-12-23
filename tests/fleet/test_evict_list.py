"""What the plan's evict list may delete, from the site's answer to the files on disk.

The answer goes through plan.fetch, the only stub is the transport; runner._apply then runs on real files in a
temporary folder. What a mistake here costs: a node that is full never takes a file the network needs more, or it
deletes one that it must keep.
"""

import contextlib
import dataclasses
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pirateface.fleet import apply, plan, runner
from pirateface.fleet.store import MANIFEST, HeldFile, Store, file_path, torrent_file

SIZE = 10


def root(name):
    return name.encode().hex().ljust(64, "0")


def infohash(name):
    return name.encode().hex().ljust(40, "0")


class EvictList(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fleet = self.home / "fleet"
        self.held = Store(self.fleet)

    def hold(self, name, repo=None, partial=False, path="weights", placed=0):
        entry = HeldFile(path, root(name), infohash(name), repo or f"o/{name}", "m", SIZE, partial, placed)
        target = file_path(self.fleet, entry)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x" * SIZE)
        self.held.entries.append(entry)
        return target

    def model(self, name, repo=None):
        file = {"path": "weights", "file_root": root(name), "size_bytes": SIZE}
        return {"repo_id": repo or f"o/{name}", "infohash": infohash(name), "files": [file]}

    def evict(self, name, **changes):
        """One entry as the site sends it. Its infohash is the file's own, not the torrent's."""
        return {"path": "weights", "file_root": root(name), "size_bytes": SIZE, "seeders": 1, "infohash": "f" * 40} | (
            changes
        )

    def answer(self, models, evict, budget):
        body = {"budget_bytes": budget, "allocated_bytes": 0, "models": models, "evict": evict}
        with mock.patch.object(plan, "request") as request:
            request.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
            return plan.fetch(budget, [])

    def apply(self, models, evict, budget, age=0):
        """The models fetched when the node applies this answer, age seconds after it came."""
        answer = self.answer(models, evict, budget)
        answer = dataclasses.replace(answer, fetched=answer.fetched - age)
        client, fetched = runner.Session(self.fleet), []

        def fetch(model, files):
            fetched.append(model.repo_id)
            target = self.fleet / model.infohash / "m" / files[0].path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"y" * SIZE)
            return "m", files

        with mock.patch.object(client, "fetch", fetch), contextlib.redirect_stdout(io.StringIO()):
            runner._apply(budget, answer, self.fleet, self.held, client)
        return fetched

    def test_a_full_node_swaps_a_named_file_for_one_the_plan_wants_more(self):
        old = self.hold("old")
        self.assertEqual(self.apply([self.model("new")], [self.evict("old")], SIZE), ["o/new"])
        self.assertFalse(old.exists())

    def test_nothing_is_deleted_while_there_is_room(self):
        old = self.hold("old")
        self.assertEqual(self.apply([self.model("new")], [self.evict("old")], 2 * SIZE), ["o/new"])
        self.assertTrue(old.exists())

    def test_an_object_without_a_usable_file_root_names_nothing(self):
        old = self.hold("old")
        torrent = infohash("old")
        for value in (None, "", 7, torrent[:-1], [root("old")], torrent):
            evict = [self.evict("old", file_root=value, infohash=torrent)]
            self.assertEqual(self.apply([self.model("new")], evict, SIZE), [], value)
        self.assertTrue(old.exists())

    def test_a_file_that_must_stay_is_kept_even_when_it_is_named(self):
        higher, same, built = self.hold("higher"), self.hold("same", repo="o/new"), self.hold("built")
        torrent_file(self.fleet, infohash("built")).write_bytes(b"")
        unrecorded = self.hold("unrecorded")
        self.held.entries.pop()
        names = ("higher", "same", "built", "unrecorded")
        models = [self.model("higher"), self.model("new")]
        self.assertEqual(self.apply(models, [self.evict(name) for name in names], 4 * SIZE), [])
        for path in (higher, same, built, unrecorded):
            self.assertTrue(path.exists(), path)

    def test_a_file_outside_the_folder_is_never_deleted(self):
        outside = self.home / "weights"
        outside.write_bytes(b"x" * SIZE)
        self.held.entries.append(
            HeldFile("../../../weights", root("out"), infohash("out"), "o/out", "m", SIZE, placed=0)
        )
        (self.fleet / infohash("out") / "m").mkdir(parents=True)
        self.apply([self.model("new")], [self.evict("out")], SIZE)
        self.assertTrue(outside.exists())

    def test_an_unfinished_download_the_plan_still_asks_for_goes_on(self):
        partial = self.hold("later", partial=True)
        models = [self.model("new"), self.model("later")]
        self.assertEqual(self.apply(models, [self.evict("later")], SIZE), ["o/later"])
        self.assertTrue(partial.exists())

    def test_a_repo_listed_twice_keeps_its_best_rank(self):
        old = self.hold("old", repo="o/both")
        models = [self.model("first", "o/both"), self.model("new"), self.model("second", "o/both")]
        self.assertEqual(self.apply(models, [self.evict("old")], SIZE), [])
        self.assertTrue(old.exists())

    def test_a_downloaded_file_is_kept_for_a_day(self):
        old = self.hold("old", placed=time.time() - apply.KEEP_SECONDS + 60)
        self.assertEqual(self.apply([self.model("new")], [self.evict("old")], SIZE), [])
        self.assertTrue(old.exists())
        self.held.entries = [dataclasses.replace(self.held.entries[0], placed=time.time() - apply.KEEP_SECONDS - 60)]
        self.assertEqual(self.apply([self.model("new")], [self.evict("old")], SIZE), ["o/new"])
        self.assertFalse(old.exists())

    def test_one_in_seeders_nodes_lets_go(self):
        old = self.hold("old")
        for draw, goes in ((0.21, False), (0.19, True)):
            with mock.patch.object(apply.random, "random", return_value=draw):
                fetched = self.apply([self.model("new")], [self.evict("old", seeders=5)], SIZE)
            self.assertEqual((fetched, old.exists()), (["o/new"], False) if goes else ([], True))

    def test_without_a_seeder_count_nothing_goes(self):
        old = self.hold("old")
        entry = self.evict("old")
        del entry["seeders"]
        for named in (entry, root("old"), *(self.evict("old", seeders=n) for n in (0, -1, None, True, "5", 0.5))):
            self.assertEqual(self.apply([self.model("new")], [named], SIZE), [], named)
        self.assertTrue(old.exists())

    def test_an_old_evict_list_deletes_nothing(self):
        old = self.hold("old")
        for age in (apply.EVICT_FRESH_SECONDS + 1, -60):  # -60: the clock was set back
            self.assertEqual(self.apply([self.model("new")], [self.evict("old")], SIZE, age), [])
        self.assertTrue(old.exists())

    def test_a_plan_that_waited_is_asked_for_again_before_a_delete(self):
        old = self.hold("old")
        stale = self.answer([self.model("new")], [self.evict("old")], SIZE)
        stale = dataclasses.replace(stale, fetched=stale.fetched - runner.POLL_SECONDS)
        fresh = self.answer([self.model("new")], [], SIZE)  # by now the network needs the file
        for answer in (fresh, plan.Unavailable("down")):
            with (
                mock.patch.object(plan, "fetch", side_effect=[answer, KeyboardInterrupt]) as fetch,
                mock.patch.object(runner.time, "sleep", side_effect=KeyboardInterrupt),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaises(KeyboardInterrupt),
            ):
                args = SimpleNamespace(budget=SIZE)
                client = runner.Session(self.fleet)
                runner._loop(args, self.fleet, self.held, stale, client, None, {}, None, "n", None, None)
            self.assertEqual(fetch.call_count, 2)
            self.assertTrue(old.exists())

    def test_the_download_time_is_kept_beside_the_entries(self):
        self.hold("old", placed=1000.0)
        self.held.save()
        manifest = self.fleet / MANIFEST
        body = json.loads(manifest.read_text())
        # What pf 0.3.14 can read: it refuses to start on an entry with any other key.
        known = {"path", "file_root", "infohash", "repo_id", "torrent_name", "size_bytes", "partial"}
        self.assertEqual(set(body["entries"][0]), known)
        again = Store(self.fleet)
        again.load()
        self.assertEqual(again.entries[0].placed, 1000.0)
        del body["placed"]  # what an older version writes: the file counts as just downloaded, from now on
        manifest.write_text(json.dumps(body))
        again.load()
        self.assertAlmostEqual(again.entries[0].placed, time.time(), delta=60)


if __name__ == "__main__":
    unittest.main()
