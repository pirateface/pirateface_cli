"""Opt-in local Smart Seeding snapshots. No peer addresses, paths, trackers or credentials."""

import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path

from pirateface import smart_seed_status
from pirateface._internal.atomic import write_bytes


class Stats:
    def __init__(self, handles, status=None):
        self.handles = handles
        self.status = status
        self.plan = {"phase": "starting", "next_plan_at": None, "budget_skips": 0, "stalls": 0, "failures": 0}
        self.previous = {}
        self.uploaded = self.downloaded = 0
        self.statuses = {}  # infohash -> what libtorrent said last
        self.lock = threading.Lock()

    def phase(self, name, delay=None):
        self.plan = {**self.plan, "phase": name, "next_plan_at": time.time() + delay if delay is not None else None}
        self.refresh_status()

    def begin_plan(self, skipped):
        self.plan = {"phase": "applying", "next_plan_at": None, "budget_skips": skipped, "stalls": 0, "failures": 0}
        self.refresh_status()

    def failed(self, error):
        stalled = isinstance(error, TimeoutError) or isinstance(error.__cause__, TimeoutError)
        self.plan = {**self.plan, "failures": self.plan["failures"] + 1, "stalls": self.plan["stalls"] + int(stalled)}
        self.refresh_status()

    def refresh_status(self):
        if self.status is None:
            return
        try:
            snapshot = self.snapshot()
        except OSError as e:
            print(f"[pirateface] smart-seed: could not read local status: {e}", file=sys.stderr)
            return
        self.status.write(self.plan["phase"], snapshot)

    def snapshot(self):
        with self.lock:
            return self._snapshot()

    def snapshot_with_statuses(self):
        with self.lock:
            return self._snapshot(), self.statuses

    def _snapshot(self):
        rows, statuses = [], {}
        handles = self.handles.copy()
        # Keep only live counters. Retiring a handle must not subtract its traffic from this run.
        previous = self.previous
        self.previous = {}
        for infohash, handle in handles.items():
            old_handle, up, down = previous.get(infohash, (None, 0, 0))
            if handle is not old_handle:
                up = down = 0
            try:
                status = handle.status()
            except RuntimeError:  # removed during the snapshot
                self.previous[infohash] = (handle, up, down)
                continue
            statuses[infohash] = status
            sent = getattr(status, "all_time_upload", 0)
            received = getattr(status, "all_time_download", 0)
            self.uploaded += max(0, sent - up)
            self.downloaded += max(0, received - down)
            self.previous[infohash] = (handle, sent, received)
            rows.append(
                {
                    "infohash": infohash,
                    "upload_Bps": getattr(status, "upload_payload_rate", 0),
                    "download_Bps": getattr(status, "download_payload_rate", 0),
                    "peers": getattr(status, "num_peers", 0),
                    "uploaded_bytes": sent,
                    "downloaded_bytes": received,
                }
            )
        self.statuses = statuses
        return {
            "schema": 1,
            "pid": os.getpid(),
            "updated_at": time.time(),
            **self.plan,
            **{key: sum(row[key] for row in rows) for key in ("upload_Bps", "download_Bps", "peers")},
            "uploaded_bytes": self.uploaded,
            "downloaded_bytes": self.downloaded,
            "ratio": self.uploaded / self.downloaded if self.downloaded else None,
            "torrents": rows,
        }

    def write(self, path):
        write_bytes(path, (json.dumps(self.snapshot()) + "\n").encode(), mode=0o600)

    def publish(self, path, stop):
        while not stop.wait(2):
            try:
                self.write(path)
            except Exception as e:  # diagnostics must never take down a running seeder
                print(f"[pirateface] stopped writing Smart Seeding stats: {e}", file=sys.stderr)
                return


def _refresh_status(stats, stop):
    while not stop.wait(smart_seed_status.REFRESH_SECONDS):
        stats.refresh_status()


@contextlib.contextmanager
def reporting(directory, fleet_dir, handles, *, budget=0, name=None, held=None):
    status = None
    if budget > 0:

        def held_bytes():
            if held is None:
                return 0
            from pirateface.fleet import store

            return sum(store.disk_bytes(fleet_dir, entry) for entry in held.entries if store.on_disk(fleet_dir, entry))

        status = smart_seed_status.Snapshot(name, budget, held_bytes)
    with contextlib.ExitStack() as stack:
        if status is not None:
            stack.enter_context(status)
        stats = Stats(handles, status=status)
        stats.refresh_status()
        stop = threading.Event()
        status_writer = None
        if status is not None:
            status_writer = threading.Thread(target=_refresh_status, args=(stats, stop), daemon=True)
            status_writer.start()
        writer = None
        path = None
        try:
            if directory is not None:
                path = Path(directory) / f"smart-seed-{os.getpid()}.json"
                try:
                    if path.parent.resolve().is_relative_to(fleet_dir.resolve()):
                        sys.exit("error: --stats-dir must be outside the Smart Seeding directory")
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    stats.write(path)
                except OSError as e:
                    sys.exit(f"error: could not write Smart Seeding stats: {e}")
                print(f"Smart Seeding stats: {path}", flush=True)
                writer = threading.Thread(target=stats.publish, args=(path, stop), daemon=True)
                writer.start()
            yield stats
        finally:
            stop.set()
            if writer is not None:
                writer.join(timeout=3)
            if status_writer is not None:
                status_writer.join(timeout=3)
            if path is not None:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
