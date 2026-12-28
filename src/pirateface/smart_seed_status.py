"""Local Smart Seeding node status snapshots and their reader. No paths, trackers, peer addresses or credentials."""

import contextlib
import json
import os
import re
import sys
import time
import uuid
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field

SCHEMA = 1
REFRESH_SECONDS = 10
_RUN_ID = re.compile(r"[a-f0-9]{32}")
_PHASE = re.compile(r"[a-z_]+")
_FILE = re.compile(r"fleet-status(?:-([A-Za-z0-9._-]{1,24}))?\.json")
_FIELDS = {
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
}


@dataclass
class Seeder:
    name: str | None
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    phase: str = "starting"
    budget_bytes: int = 0
    held_bytes: int = 0
    torrents: int = 0
    peers: int = 0
    upload_Bps: int = 0
    download_Bps: int = 0
    updated_at: int = 0


def _state_dir():
    from pirateface.work import checkpoint

    return checkpoint.STATE_FILE.parent


def _path(name):
    return _state_dir() / f"fleet-status{'' if name is None else '-' + name}.json"


def _live_path(run_id):
    return _state_dir() / f"fleet-live-{run_id}.lock"


def _read(path):
    try:
        with path.open("rb") as stream:
            return json.loads(stream.read(4096))
    except (OSError, ValueError, RecursionError):
        return None


def _snapshot(name):
    data = _read(_path(name))
    if not isinstance(data, dict) or set(data) != _FIELDS:
        return None
    try:
        node = Seeder(**data)
    except TypeError:
        return None
    if node.name != name:
        return None
    if not isinstance(node.run_id, str) or not _RUN_ID.fullmatch(node.run_id):
        return None
    if not isinstance(node.phase, str) or not _PHASE.fullmatch(node.phase):
        return None
    if any(
        type(value) is not int or not 0 <= value < 2**64
        for value in (
            node.budget_bytes,
            node.held_bytes,
            node.torrents,
            node.peers,
            node.upload_Bps,
            node.download_Bps,
            node.updated_at,
        )
    ):
        return None
    return node


def _active(node):
    try:
        with _live_path(node.run_id).open("rb", buffering=0) as live:
            try:
                if os.name == "nt":
                    live.read(1)
                else:
                    import fcntl

                    fcntl.flock(live, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except (BlockingIOError, PermissionError):
                return True
    except FileNotFoundError:
        pass
    return False


def _remove_live(path):
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def rows(selected):
    for path in sorted(_state_dir().glob("fleet-status*.json")):
        match = _FILE.fullmatch(path.name)
        if not match or (selected is not None and match[1] != selected):
            continue
        if not (node := _snapshot(match[1])):
            continue
        row = asdict(node)
        row.pop("run_id")
        yield dict(row, active=_active(node))


def summary(row):
    from pirateface import ui

    status = "running" if row["active"] else "stopped"
    parts = [
        row["name"] or "(unnamed)",
        status,
        row["phase"],
        f"{ui.size(row['held_bytes'])}/{ui.size(row['budget_bytes'])}",
        ui.many(row["torrents"], "torrent"),
        ui.many(row["peers"], "peer"),
    ]
    if row["upload_Bps"]:
        parts.append(f"up {ui.size(row['upload_Bps'])}/s")
    if row["download_Bps"]:
        parts.append(f"down {ui.size(row['download_Bps'])}/s")
    return "  ".join(parts)


class Snapshot:
    """Publishes one Smart Seeding node's local status while it runs, keeping the last snapshot when it stops."""

    def __init__(self, name, budget_bytes, held_bytes):
        self.name = name
        self.run_id = uuid.uuid4().hex
        self.budget_bytes = int(budget_bytes)
        self._held_bytes = held_bytes
        self.path = _path(name)
        self.live_path = _live_path(self.run_id)
        self._stack = None
        self._warned = False

    def __enter__(self):
        from pirateface.work import state

        if previous := _snapshot(self.name):
            _remove_live(_live_path(previous.run_id))
        self._stack = ExitStack()
        self._stack.__enter__()
        self._stack.callback(_remove_live, self.live_path)
        try:
            self._stack.enter_context(state.lock_file(self.live_path))
        except (OSError, state.CheckpointLocked) as e:
            print(f"Could not mark Smart Seeding node as running: {e}", file=sys.stderr)
        return self

    def __exit__(self, *_):
        if self._stack is not None:
            self._stack.close()
            self._stack = None
        return False

    def _held(self):
        try:
            return max(0, int(self._held_bytes()))
        except OSError:
            return 0

    def write(self, phase, snapshot):
        from pirateface.work import checkpoint

        data = {
            "name": self.name,
            "run_id": self.run_id,
            "phase": phase,
            "budget_bytes": self.budget_bytes,
            "held_bytes": self._held(),
            "torrents": len(snapshot["torrents"]),
            "peers": int(snapshot["peers"]),
            "upload_Bps": int(snapshot["upload_Bps"]),
            "download_Bps": int(snapshot["download_Bps"]),
            "updated_at": int(time.time()),
        }
        try:
            checkpoint._write(self.path, data)
        except OSError as e:
            if not self._warned:
                self._warned = True
                print(f"[pirateface] smart-seed: could not save local status: {e}", file=sys.stderr)
