"""The Smart Seeding directory's state: which files this command placed there, and what it may evict.

The manifest is the only record of ownership: eviction deletes files only when a manifest entry names
them and the plan's evict list also names them, so nothing outside the node's own placements is ever
touched. Every path is re-checked against the Smart Seeding directory at delete time."""

import json
from dataclasses import dataclass, field
from pathlib import Path

from pirateface._internal.atomic import write_bytes

MANIFEST = "state.json"


class StoreError(Exception):
    """The Smart Seeding directory's manifest could not be read: the command refuses to run rather than guess
    what it owns."""


@dataclass(frozen=True)
class HeldFile:
    path: str  # the file's path inside its torrent (what the plan names)
    file_root: str
    infohash: str
    repo_id: str
    torrent_name: str  # the folder the torrent writes under the Smart Seeding directory
    size_bytes: int
    partial: bool = False  # True when the file is only partly on disk: size_bytes is the actual on-disk size


@dataclass
class Store:
    fleet_dir: Path
    entries: list = field(default_factory=list)

    def load(self):
        """The manifest's entries; an empty Smart Seeding directory holds nothing."""
        manifest = self.fleet_dir / MANIFEST
        if not manifest.exists():
            return
        try:
            body = json.loads(manifest.read_text())
            self.entries = [HeldFile(**entry) for entry in body["entries"]]
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise StoreError(f"could not read the Smart Seeding directory's manifest ({manifest}): {e}") from e
        self._migrate()

    def _migrate(self):
        """Move held files from the old shared layout, <fleet>/<info.name>/<path>, to their torrent's own folder.
        When two entries claim one old path the first takes it; the others are pruned and refetched, and
        libtorrent's check at startup demotes the first to a partial if the bytes were the other torrent's."""
        root = self.fleet_dir.resolve()
        moved = 0
        for entry in self.entries:
            new = file_path(self.fleet_dir, entry)
            old = self.fleet_dir / entry.torrent_name / entry.path
            if new.exists() or not old.is_file():
                continue
            if not (old.resolve().is_relative_to(root) and new.resolve().is_relative_to(root)):
                continue
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
            moved += 1
        if moved:
            print(f"[pirateface] smart-seed: moved {moved} held files into per-torrent folders")

    def save(self):
        write_bytes(
            self.fleet_dir / MANIFEST,
            json.dumps({"entries": [entry.__dict__ for entry in self.entries]}, indent=1).encode(),
        )

    def held_roots(self):
        """The distinct file roots held, falling back to the infohash when a plan carried no file root:
        what the plan's holding parameter asks with. Partials are not reported: they are not usable
        files, and the plan must ask the worker to fetch them again."""
        return list(dict.fromkeys(entry.file_root or entry.infohash for entry in self.entries if not entry.partial))

    def evictable(self, evict):
        return evictable(self.entries, evict)


def evictable(entries, evict):
    """The held entries the plan's evict list names, by file root, infohash or infohash/path."""
    named = set(evict)
    return [
        entry
        for entry in entries
        if entry.file_root in named or entry.infohash in named or f"{entry.infohash}/{entry.path}" in named
    ]


def torrent_dir(fleet_dir, infohash):
    """Each torrent's own save path: listings that share an info.name never share a file."""
    return Path(fleet_dir) / infohash


def on_disk(fleet_dir, entry):
    """True when the entry's file is still inside the Smart Seeding directory: the one check every delete and
    every byte count goes through."""
    path = file_path(fleet_dir, entry).resolve()
    return path.is_file() and path.is_relative_to(Path(fleet_dir).resolve())


def allocated_bytes(path):
    """The bytes a file holds on disk. libtorrent creates a file sparse at its full length, so st_size overstates
    a partial file. Where the platform reports no st_blocks, st_size is all there is."""
    st = Path(path).stat()
    blocks = getattr(st, "st_blocks", None)
    return st.st_size if blocks is None else min(st.st_size, blocks * 512)


def file_path(fleet_dir, entry):
    return torrent_dir(fleet_dir, entry.infohash) / entry.torrent_name / entry.path


def occupied_bytes(fleet_dir, entries):
    total = 0
    for entry in entries:
        if not on_disk(fleet_dir, entry):
            continue
        if entry.partial:
            # A partial entry records the size at record time; count what is on disk now.
            try:
                total += allocated_bytes(file_path(fleet_dir, entry))
            except OSError:
                total += entry.size_bytes
        else:
            total += entry.size_bytes
    return total
