"""pf seed --budget stopped and started again, run as a user runs it against a local site.

What a mistake here costs: a restart offers to delete pf's own unfinished download, or fetches it all again, or goes
over the budget; the output reads like a failure; Ctrl-C leaves a terminal that does not answer.
"""

import json
import os
import signal
import threading
import time
import unittest

from pirateface.fleet.store import allocated_bytes
from tests.fleet.local_site import LocalSite

MB = 1_000_000


def noise(size):
    return os.urandom(size)


class Case(unittest.TestCase):
    def start(self, site, *options, **how):
        pf = site.pf_seed(*options, **how)
        if pf.stdout:
            self.addCleanup(pf.stdout.close)
        self.addCleanup(pf.wait)
        self.addCleanup(pf.kill)
        return pf

    def read_until(self, pf, *wanted, terminal=None):
        """pf's output, on its pipe or the terminal, until every one of these texts was in it."""
        timer = threading.Timer(40, pf.kill)
        timer.start()
        shown = b""
        while not all(text.encode() in shown for text in wanted):
            part = os.read(terminal or pf.stdout.fileno(), 65536)
            if not part:
                self.fail(f"pf ended before it said {wanted}:\n{shown.decode()}")
            shown += part
        timer.cancel()
        return shown.decode()

    def wait_for(self, what):
        deadline = time.monotonic() + 40
        while not what():
            self.assertLess(time.monotonic(), deadline, "pf never got there")
            time.sleep(0.05)

    def held(self, site):
        """{path: whether it is whole} from the manifest."""
        manifest = site.root / "cache" / "fleet" / "state.json"
        if not manifest.exists():
            return {}
        return {entry["path"]: not entry["partial"] for entry in json.loads(manifest.read_text())["entries"]}

    def wait_until_held(self, site, expected):
        deadline = time.monotonic() + 40
        while (held := self.held(site)) != expected:
            self.assertLess(time.monotonic(), deadline, f"pf holds {held}, not {expected}")
            time.sleep(0.05)

    def on_disk(self, site):
        folder = site.root / "cache" / "fleet"
        return sum(allocated_bytes(path) for path in folder.rglob("*.bin"))


class UnfinishedDownload(Case):
    def killed_halfway(self, new=MB):
        """A site whose first model, big.bin of 6 MB, was partly fetched when pf was killed."""
        site = LocalSite(
            self,
            {"org/big": {"big.bin": noise(6 * MB), "x": b"x"}, "org/new": {"new.bin": noise(new), "x": b"x"}},
            {"org/big": ["big.bin"], "org/new": ["new.bin"]},
        )
        site.cut = 3 * MB
        pf = self.start(site)
        self.wait_for(lambda: site.sent and self.on_disk(site) > 2 * MB)
        pf.kill()
        pf.wait()
        site.cut, site.sent = None, 0
        site.released.set()
        return site

    def test_it_is_finished_first_from_the_bytes_on_disk_though_the_plan_no_longer_names_it(self):
        site = self.killed_halfway()
        del site.models[0]
        shown = self.read_until(self.start(site), "org/new  1 file")
        self.assertIn("org/big  1 file, 6.0 MB: big.bin", shown)
        self.assertNotIn("not in the manifest", shown)
        self.wait_until_held(site, {"big.bin": True, "new.bin": True})
        self.assertLess(site.sent, 6 * MB)

    def test_it_makes_room_when_it_no_longer_fits_the_budget(self):
        site = self.killed_halfway()
        shown = self.read_until(self.start(site, "--budget", "2M"), "org/new  1 file")
        self.assertNotIn("not in the manifest", shown)
        self.wait_until_held(site, {"new.bin": True})
        self.assertLess(self.on_disk(site), 2 * MB)

    def test_it_makes_room_for_other_files_once_it_stalled(self):
        site = self.killed_halfway(new=5 * MB)  # does not fit beside the 2 MB or more of big.bin
        del site.torrents[f"/api/torrents/{site.models.pop(0)['infohash']}.torrent"]
        lost = self.start(site, "--budget", "6100K", environ={"PF_METADATA_TIMEOUT": "1"})
        self.read_until(lost, "asking again later", "budget is full")  # the second comes after the save
        lost.kill()
        lost.wait()
        shown = self.read_until(self.start(site, "--budget", "6100K"), "org/new  1 file")
        self.assertNotIn("not in the manifest", shown)
        self.wait_until_held(site, {"new.bin": True})

    def test_pf_0_3_14_still_reads_the_manifest(self):
        site = self.killed_halfway()
        known = {"path", "file_root", "infohash", "repo_id", "torrent_name", "size_bytes", "partial"}
        for entry in json.loads((site.root / "cache" / "fleet" / "state.json").read_text())["entries"]:
            self.assertLessEqual(set(entry), known)


class Output(Case):
    def test_a_restart_with_a_full_budget_says_what_is_seeded_and_what_does_not_fit(self):
        files = {f"org/{name}": {f"{name}.bin": noise(size), "x": b"x"} for name, size in SIZES.items()}
        site = LocalSite(self, files, {f"org/{name}": [f"{name}.bin"] for name in SIZES})
        pf = self.start(site, "--budget", "3M")
        self.wait_until_held(site, {"one.bin": True, "two.bin": True})
        pf.kill()
        pf.wait()
        shown = self.read_until(self.start(site, "--budget", "3M"), "budget is full", "seeding the 2 files")
        self.assertIn("2 more wanted files do not fit", shown)
        self.assertNotIn("skipped", shown)


SIZES = {"one": MB, "two": MB, "large": 5 * MB, "larger": 6 * MB}


@unittest.skipIf(os.name == "nt", "no Ctrl-C to one child process on Windows")
class CtrlC(Case):
    def test_at_the_question_about_unrecorded_files_pf_ends(self):
        site = LocalSite(self, {"org/one": {"one.bin": b"1", "x": b"x"}})
        leftover = site.root / "cache" / "fleet" / ("d" * 40) / "leftover.bin"
        leftover.parent.mkdir(parents=True)
        leftover.write_bytes(b"d")
        ours, theirs = os.openpty()
        self.addCleanup(os.close, ours)
        self.addCleanup(os.close, theirs)
        pf = self.start(site, terminal=theirs)
        self.read_until(pf, "Delete them?", terminal=ours)
        pf.send_signal(signal.SIGINT)
        self.assertEqual(pf.wait(10), 130)
        self.assertTrue(leftover.exists())

    def test_a_second_one_ends_the_wait_for_a_tracker_without_a_traceback(self):
        site = LocalSite(self, {"org/one": {"one.bin": noise(MB), "x": b"x"}})
        pf = self.start(site, tracker=True)
        self.wait_for(lambda: self.held(site).get("one.bin") and site.announced)
        pf.send_signal(signal.SIGINT)
        self.read_until(pf, "press Ctrl-C again")
        time.sleep(1)  # into libtorrent's own wait, where Python runs no signal handler
        self.assertIsNone(pf.poll())
        pf.send_signal(signal.SIGINT)
        pf.wait(3)
        self.assertNotIn(b"Traceback", pf.stdout.read())


if __name__ == "__main__":
    unittest.main()
