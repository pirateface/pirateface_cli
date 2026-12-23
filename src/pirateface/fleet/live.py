"""What Smart Seeding does right now: a few lines at the bottom of the terminal, redrawn every second, or one plain
line every ten minutes where nothing can be redrawn. No peer addresses are shown."""

import contextlib
import os
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

import libtorrent as lt

from pirateface import ui
from pirateface.magnet import _CHECKING

LOOK_SECONDS = 1
PLAIN_SECONDS = 10 * 60
_DOWNLOADING = (lt.torrent_status.downloading, lt.torrent_status.downloading_metadata)
MODELS = 3  # the busiest ones are named


def _files(entries):
    return ui.many(len(entries), "file") + f", {ui.size(sum(entry.size_bytes for entry in entries))}"


class Status:
    """Looks at the open torrents; its texts say what it saw last."""

    def __init__(self, held, stats):
        self.held, self.stats = held, stats
        self.started = time.monotonic()  # stands still while the computer sleeps, on Linux and macOS
        self.leechers = set()  # addresses that got anything from us in this run; only their number is shown
        self.last_upload = None
        self.sent = self.connected = 0
        self.pulling = {}  # infohash -> addresses that receive bytes right now
        self.row = {"torrents": []}

    def look(self):
        self.row, self.pulling = self.stats.snapshot(), {}
        self.connected = 0
        for torrent in self.row["torrents"]:
            state = self.stats.statuses[torrent["infohash"]].state
            if not (torrent["upload_Bps"] or torrent["download_Bps"] or state in _DOWNLOADING):
                self.connected += torrent["peers"]
                continue  # asking for the peers costs more than all the rest
            with contextlib.suppress(Exception):  # removed meanwhile
                peers = self.stats.handles[torrent["infohash"]].get_peer_info()
                # A web seed is no peer.
                self.connected += sum(peer.connection_type == peer.standard_bittorrent for peer in peers)
                self.leechers |= {peer.ip[0] for peer in peers if peer.total_upload}
                if now := {peer.ip[0] for peer in peers if peer.payload_up_speed and not peer.flags & peer.seed}:
                    self.pulling[torrent["infohash"]] = now
        if self.row["uploaded_bytes"] > self.sent:
            self.sent, self.last_upload = self.row["uploaded_bytes"], time.monotonic()

    def up(self):
        return ui.duration(time.monotonic() - self.started)

    def seeding(self):
        """The files that peers can get from us, those they cannot get yet, and what this run has done."""
        seen, whole = self.stats.statuses, [entry for entry in self.held.entries if not entry.partial]
        failed = [e for e in whole if e.infohash in seen and seen[e.infohash].errc.value()]
        checking = [e for e in whole if e.infohash in seen and seen[e.infohash].state in _CHECKING and e not in failed]
        ready = [e for e in whole if e.infohash in seen and e not in checking and e not in failed]
        parts = [f"seeding {_files(ready)}, from {ui.many(len({e.repo_id for e in ready}), 'model')}"] if ready else []
        parts += [f"checking {_files(checking)}"] if checking else []
        parts += [f"{ui.many(len(failed), 'file')} with a disk error"] if failed else []
        return f"{', '.join(parts) or 'seeding nothing yet'} | up {self.up()} | {ui.size(self.sent)} sent"

    def sending(self):
        """Who gets bytes from us right now, one text for each line."""
        if not self.row["torrents"]:
            return []
        peers = f"{ui.many(self.connected, 'peer')} connected"
        if self.pulling:
            leechers = ui.many(len(set().union(*self.pulling.values())), "leecher")
            return [f"sending {ui.size(self.row['upload_Bps'])}/s to {leechers} | {peers}"]
        ago = self.last_upload and f"last upload {ui.duration(time.monotonic() - self.last_upload)} ago"
        return [f"nobody is downloading from you right now | {peers}", ago or "nothing sent yet"]

    def models(self):
        """The models being pulled, fastest first."""
        names = {entry.infohash: ui.printable(entry.repo_id) for entry in self.held.entries}
        rows = sorted(self.row["torrents"], key=lambda torrent: -torrent["upload_Bps"])
        return [
            f"{names.get(row['infohash'], '?')}  {ui.size(row['upload_Bps'])}/s to {len(self.pulling[row['infohash']])}"
            for row in rows
            if row["infohash"] in self.pulling
        ]

    def waiting(self):
        """Why nothing is downloaded, and when pf looks again; empty while it works on a plan."""
        plan = self.stats.plan
        if plan["next_plan_at"] is None:
            return []
        left = ui.duration(max(plan["next_plan_at"] - time.time(), 0))
        if plan["phase"] == "retry":
            return [f"the last check for new files failed | next try in {left}"]
        failed = plan["failures"] and f"{ui.many(plan['failures'], 'download')} failed"
        why = ("budget full, " if plan["budget_skips"] else "") + (failed or "all downloads done")
        return [f"{why} | next check for new files in {left}"]

    def lines(self, width):
        lines = [self.seeding(), *self.sending()]
        if models := self.models():
            shown = min(len(models), MODELS)
            while shown > 1 and len(_joined(models, shown)) > width:
                shown -= 1
            lines.append(_joined(models, shown))
        return lines + self.waiting()

    def closing(self):
        sent = self.stats.snapshot()["uploaded_bytes"]
        to = f" to {ui.many(len(self.leechers), 'leecher')}" if self.leechers else ""  # one may come and go unseen
        return f"seeded for {self.up()}, sent {ui.size(sent) if sent else 'nothing: nobody downloaded'}{to}"


def _joined(models, shown):
    more = f" and {len(models) - shown} more" if shown < len(models) else ""
    return " | ".join(models[:shown]) + more


class Terminal:
    """Keeps a block of lines below everything pf prints. While it is open, sys.stdout and sys.stderr go through it,
    and the download bars are drawn as lines of the block."""

    def __init__(self, status):
        self.status, self.drawn, self.lock, self.open = status, [], threading.RLock(), True
        self.streams = sys.stdout, sys.stderr

    def __enter__(self):
        sys.stdout, sys.stderr = (Above(self, stream) for stream in self.streams)
        return self

    def __exit__(self, *_):
        with self.lock:
            for above, stream in zip((sys.stdout, sys.stderr), self.streams, strict=True):
                self.put(above.rest, stream)  # a line without its end
            sys.stdout, sys.stderr = self.streams
            self.open = False

    def put(self, text="", stream=None, lines=()):
        """Print text where the block was, and the block with these lines below it."""
        out, (width, height) = self.streams[1], shutil.get_terminal_size()
        with self.lock:
            # A terminal made narrower has wrapped the lines that are there.
            rows = min(sum(-(-max(len(line), 1) // width) for line in self.drawn), height - 1)
            out.write(f"\r\x1b[{rows}A\x1b[J" if rows else "")
            if text:
                out.flush()
                stream.write(text)
                stream.flush()
            self.drawn = [
                line if len(line) < width else line[: max(width - 4, 0)] + "..." for line in lines[: height - 1]
            ]
            out.write("".join(f"{line}\n" for line in self.drawn))
            out.flush()

    def show(self):
        lines = self.status.lines(shutil.get_terminal_size().columns - 1)
        lines = ["", *(line.encode("ascii", "backslashreplace").decode() for line in lines)]
        lines += ui.bars()  # before the lock: ui.say() holds the lock of the bars while it waits for this one
        with self.lock:
            if self.open:
                self.put(lines=lines)


class Above:
    """A stream whose lines appear above the block."""

    def __init__(self, terminal, stream):
        self.terminal, self.stream, self.rest = terminal, stream, ""
        self.bars = Path(os.devnull).open("w", encoding="utf-8")  # noqa: SIM115  the bars write here

    def write(self, text):
        with self.terminal.lock:
            whole, newline, self.rest = (self.rest + text).rpartition("\n")
            if newline:
                self.terminal.put(whole + newline, self.stream, self.terminal.drawn)
        return len(text)

    def __getattr__(self, name):
        return getattr(self.stream, name)


@contextlib.contextmanager
def shown(held, stats, redraw=True):
    """Show the status while pf seeds, and one closing line at the end. redraw: False to print plain lines only."""
    if ui.QUIET:
        yield
        return
    status, stop = Status(held, stats), threading.Event()
    redraw = redraw and ui.redraws(sys.stdout) and ui.redraws(sys.stderr)

    def end():
        if not stop.is_set():
            stop.set()
            if redraw:
                terminal.__exit__()
            if stats.previous:  # any torrent was open
                print(f"[pirateface] smart-seed: {status.closing()}", file=sys.stderr, flush=True)

    def follow():
        plain = time.monotonic() + PLAIN_SECONDS
        while not stop.wait(LOOK_SECONDS):
            try:
                status.look()
                if redraw:
                    terminal.show()
                elif time.monotonic() >= plain and status.sending():
                    plain += PLAIN_SECONDS
                    line = " | ".join([status.seeding(), *status.sending(), *status.waiting()])
                    ui.say(f"[pirateface] smart-seed: {line}", sys.stderr)
            except Exception as e:  # what is shown must never take down a running seeder
                end()
                print(f"[pirateface] smart-seed: stopped showing the status: {e}", file=sys.stderr)

    def terminated(number, _frame):
        with contextlib.suppress(Exception):
            end()
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)

    terminal = Terminal(status).__enter__() if redraw else None
    if signal.getsignal(signal.SIGTERM) is signal.SIG_DFL and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, terminated)
    threading.Thread(target=follow, daemon=True).start()
    try:
        yield
    finally:
        end()
