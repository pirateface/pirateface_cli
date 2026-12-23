"""What a user sees while pf seed --budget seeds: the real command, on a terminal of a known width and without one.

What a mistake here costs: a seeder that works looks dead, or says that it sends to people who take nothing; a log
fills with lines that were meant to be redrawn.
"""

import os
import re
import select
import signal
import socket
import struct
import subprocess
import threading
import time
import unittest

import libtorrent as lt

from tests.fleet.local_site import LocalSite
from tests.fleet.screen import Screen

MB = 1_000_000
IDLE = "0 B/s, nobody is downloading | 0 B sent | 0 peers connected"
HOLDING = r"\n    seeding     2 files, 6\.0 MB, from 1 model \| running \d+ s\n"


class Seeder:
    """pf seeding one model of 6 MB, and whoever downloads it."""

    def __init__(self, test, columns=None, site=None, term="xterm", budget="1G", **options):
        self.test = test
        site = self.site = site or LocalSite(test, {"org/one": {"one.bin": os.urandom(6 * MB), "x": b"x"}})
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        environ = {"PF_LISTEN": f"127.0.0.1:{self.port}", "TERM": term}
        terminal = None
        if columns:
            self.ours, terminal = os.openpty()
            test.addCleanup(os.close, self.ours)
            test.addCleanup(os.close, terminal)
            self.terminal = terminal
            self.screen, self.output = Screen(columns), ""
            self.set_columns(columns)
        self.pf = site.pf_seed("--budget", budget, terminal=terminal, environ=environ, **options)
        test.addCleanup(self.pf.wait)
        test.addCleanup(self.pf.kill)

    def set_columns(self, columns):
        import fcntl
        import termios

        fcntl.ioctl(self.ours, termios.TIOCSWINSZ, struct.pack("HHHH", 40, columns, 0, 0))
        self.screen.resize(columns)

    def leech(self):
        """Take the model at 1.5 MB/s, from pf alone. The session stops when it is dropped."""
        off = dict.fromkeys(("enable_dht", "enable_lsd", "enable_upnp", "enable_natpmp"), False)
        session = lt.session({"listen_interfaces": "127.0.0.1:0", **off})
        [torrent] = self.site.torrents.values()
        atp = lt.load_torrent_buffer(torrent)
        atp.url_seeds, atp.save_path, atp.download_limit = [], str(self.site.root / "leecher"), 3 * MB // 2
        session.add_torrent(atp).connect_peer(("127.0.0.1", self.port))
        return session

    def see(self, *patterns):
        """The screen, as soon as it shows every pattern."""
        deadline = time.monotonic() + 30
        while not all(re.search(pattern, self.screen.text()) for pattern in patterns):
            self.test.assertLess(time.monotonic(), deadline, f"no {patterns} in:\n{self.screen.text()}")
            if select.select([self.ours], [], [], 0.1)[0]:
                output = os.read(self.ours, 65536).decode()
                self.output += output
                self.screen.feed(output)
        return self.screen.text()


@unittest.skipIf(os.name == "nt", "needs a pseudo-terminal")
class OnATerminal(unittest.TestCase):
    def test_idle_then_a_leecher_then_the_closing_line(self):
        seeder = Seeder(self, columns=80)
        seeder.see(
            HOLDING
            + "    up          "
            + re.escape(IDLE)
            + r"\n    down        0 B/s \| all downloads done, next check"
        )
        session = seeder.leech()
        shown = seeder.see(
            HOLDING + r"    up          [\d.]+ [kM]B/s to 1 leecher \| .* sent \| 1 peer connected\n"
            r"    down        0 B/s \| .*\n {16}org/one  [\d.]+ [kM]B/s to 1$"
        )
        self.assertNotIn("nobody", shown)
        seeder.see(r"\| 6\.0 MB sent")
        del session
        shown = seeder.see(r"up          0 B/s, nobody is downloading \| 6\.0 MB sent, last \d+ s ago")
        self.assertNotIn("leecher", shown)
        for once in ("    up  ", "    down  ", "pledged", "swarm   org/one"):
            self.assertEqual(len(re.findall(once, shown)), 1, shown)
        seeder.pf.send_signal(signal.SIGINT)
        shown = seeder.see(r"seeded for \d+ s, sent 6\.0 MB to 1 leecher\n", "Stopped")
        self.assertNotIn("nobody", shown)

    def test_downloads_are_drawn_below_and_who_sends_or_never_answers_is_no_peer(self):
        files = {f"org/{name}": {f"{name}.bin": os.urandom(20 * MB), "x": b"x"} for name in ("one", "two")}
        site = LocalSite(self, files, slow=dict.fromkeys(files, 2 * MB))
        silent = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(silent.close)
        site.peers = {bytes.fromhex(model["infohash"]): silent.getsockname()[1] for model in site.models}
        seeder = Seeder(self, columns=100, site=site, tracker=True)
        shown = seeder.see(r"down        [\d.]+ MB/s, 2 downloads\nmodel-0 .* MB/s\nmodel-1 .* [1-9][\d.]* MB/s")
        self.assertIn("0 peers connected", shown)
        self.assertNotRegex(seeder.output, r"[1-9]\d* peers? connected")  # nor before the first bytes came
        self.assertEqual(shown.count("files ·"), 2, shown)

    def test_models_that_start_after_the_first_redraw_keep_their_lines(self):
        files = {f"org/m{number}": {f"{number}.bin": os.urandom(MB), "x": b"x"} for number in range(9)}
        site = LocalSite(self, files, slow=dict.fromkeys(files, MB // 2))  # four at a time, two seconds each
        shown = Seeder(self, columns=80, site=site).see(r"seeding     18 files", "all downloads done")
        self.assertEqual(sorted(re.findall(r"(?m)^swarm   (org/m\d)  2 files", shown)), sorted(files), shown)
        for once in ("    seeding  ", "    up  ", "    down  "):
            self.assertEqual(shown.count(once), 1, shown)

    def test_small_downloads_that_fill_the_budget_end_in_a_calm_state(self):
        names = ("one", "two", "three", "four")
        files = {f"org/{name}": {f"{name}.bin": os.urandom(MB), "x": b"x"} for name in names}
        files["org/large"] = {"large.bin": b"1" * 9 * MB, "x": b"x"}
        rates = {repo_id: MB // number for number, repo_id in enumerate(files, 1)}  # the last bar ends last
        for term in ("xterm", "dumb"):
            with self.subTest(term):
                site = LocalSite(self, files, {repo_id: [next(iter(files[repo_id]))] for repo_id in files}, slow=rates)
                seeder = Seeder(self, columns=300, site=site, term=term, budget="6M")
                shown = seeder.see(r"1 more wanted file does not fit in .* makes room")
                self.assertRegex(shown, r"(?m)^\[pirateface\] smart-seed: 1 more wanted file")
                if term == "xterm":
                    shown = seeder.see(
                        r"seeding     4 files, 4\.0 MB, from 4 models",
                        r"\n    down        0 B/s \| budget full, next check for new files in \d\d min$",
                    )
                self.assertNotIn("files ·", shown)

    def test_a_narrower_window_leaves_nothing_behind(self):
        seeder = Seeder(self, columns=80)
        seeder.see(re.escape(IDLE))
        seeder.set_columns(40)
        shown = seeder.see(r"0 B/s, nobody is dow\.\.\.")
        self.assertEqual(len(re.findall("nobody", shown)), 1, shown)
        self.assertEqual(len(re.findall(r"seeding     2 files", shown)), 1, shown)

    def test_a_terminal_that_takes_no_output_does_not_keep_pf_alive(self):
        import termios

        seeder = Seeder(self, columns=80)
        seeder.see(re.escape(IDLE))
        termios.tcflow(seeder.terminal, termios.TCOOFF)  # what Ctrl-S does
        time.sleep(2.5)  # the next redraw waits in there now
        seeder.pf.terminate()
        self.assertEqual(seeder.pf.wait(10), -signal.SIGTERM)

    def test_an_error_in_the_closing_line_changes_nothing_about_the_stop(self):
        seeder = Seeder(self, columns=80, setup="from pirateface.fleet import live; live.Status.closing = None")
        seeder.see(re.escape(IDLE))
        seeder.pf.send_signal(signal.SIGINT)
        shown = seeder.see(r"\nStopped\.")
        self.assertNotIn("Traceback", shown)
        self.assertNotIn("nobody", shown)
        self.assertEqual(seeder.pf.wait(10), 130)


class WithoutATerminal(unittest.TestCase):
    def test_one_plain_line_at_a_time(self):
        seeder = Seeder(self, setup="from pirateface.fleet import live; live.PLAIN_SECONDS = 3")
        line = r"\[pirateface\] smart-seed: seeding 2 files, 6\.0 MB, from 1 model \| running \d+ s \| up 0 B/s, nobody is downloading from you right now \| 0 B sent \| 0 peers connected \| down 0 B/s \| all downloads done, next check"
        timer = threading.Timer(30, seeder.pf.kill)
        timer.start()
        self.addCleanup(timer.cancel)
        shown = ""
        while not re.search(line, shown):
            read = seeder.pf.stdout.readline().decode()
            self.assertTrue(read, shown)
            shown += read
        self.assertNotIn("\x1b", shown)
        self.assertEqual(shown.count("| running "), 1, shown)
        seeder.pf.terminate()
        rest = seeder.pf.communicate()[0].decode()
        if os.name != "nt":  # there it ends without a word
            self.assertRegex(rest, r"seeded for \d+ s, sent nothing: nobody downloaded")
            self.assertEqual(seeder.pf.returncode, -signal.SIGTERM)

    def test_quiet_says_nothing_of_it(self):
        site = LocalSite(self, {"org/one": {"one.bin": b"1" * MB, "x": b"x"}})
        setup = "from pirateface.fleet import live; live.PLAIN_SECONDS = 1"
        pf = site.pf_seed(environ={"PF_QUIET": "1"}, setup=setup)
        self.addCleanup(pf.wait)
        with self.assertRaises(subprocess.TimeoutExpired):
            pf.communicate(timeout=6)
        pf.terminate()
        self.assertNotIn(b"seeding 2 files", pf.communicate()[0])


if __name__ == "__main__":
    unittest.main()
