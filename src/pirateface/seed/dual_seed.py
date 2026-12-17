"""pf seed --dual-seed: add the Model Packing Standard v1.1 torrent alongside your 1.0 torrent, keeping both active.

The 1.1 twin (info.name = <org>--<repo>@<commit_12>) is fetched directly from Pirate Face by the 1.0 torrent's
40-char v1 infohash so piece length, pad convention, and dotfile filtering match the site's 1.1 torrent byte
for byte without re-hashing locally. Both hybrid 1.0 and v1-only 1.0 torrents are covered.

No data is copied: payload files from the 1.0 torrent are hardlinked into <save_path>/<new_name>/ on the same
filesystem (verified before writing). BEP 47 pad files (attr=p) listed in the v1.1 torrent are virtual zero
padding and are not materialized; any non-BEP-47 .pad/ entries are hardlinked from the 1.0 folder if present
or created as sparse zero-filled files. The 1.1 twin is added paused, rechecked against the hardlinked bytes,
and started only on 100% verification; the 1.0 torrent is never removed."""

import contextlib
import ctypes
import errno
import os
import re
import subprocess
import sys
from pathlib import Path

import libtorrent as lt

from pirateface import ui
from pirateface._internal.files import size_matches
from pirateface._internal.folders import packing_name, repo_folder
from pirateface._internal.key import read_key
from pirateface._internal.regex import REPO_STRICT
from pirateface.client import api, torrent
from pirateface.client.files import PAD_DIR
from pirateface.config import API
from pirateface.listing import collisions, unsafe_path
from pirateface.seed import clients, package, user
from pirateface.seed.upgrade.models import MAX_PROBLEMS
from pirateface.seed.user import SeedError

_V11_SUFFIX = re.compile(r"@[0-9a-f]{12}$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
_DRY_RUN_SAMPLE = 10

_MIB = 1024 * 1024
_GIB = 1024 * 1024 * 1024
_RAM_SAFETY_FLOOR = 2 * _GIB
_FALLBACK_RAM_BUDGET = 4 * _GIB
_MIN_AUTO_RAM_BUDGET = 256 * _MIB
_MAX_AUTO_RAM_BUDGET = 16 * _GIB
_VM_STAT_PAGE_SIZE = re.compile(r"page size of (\d+) bytes", re.IGNORECASE)
_VM_STAT_LINE = re.compile(r"^([^:]+):\s+(\d+)\.?$")


def estimate_ram_bytes(payload_bytes):
    """Estimate added client RAM for one v1.1 hybrid torrent (~4 MiB per GiB of payload)."""
    if not isinstance(payload_bytes, int) or payload_bytes <= 0:
        return 0
    return (payload_bytes * 4 + 1023) // 1024


def _fmt_bytes(n):
    """Format a byte count in binary units (B, KiB, MiB, GiB, TiB)."""
    if n >= 1 << 40:
        return f"{n / (1 << 40):.2f} TiB"
    if n >= 1 << 30:
        return f"{n / (1 << 30):.2f} GiB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MiB"
    if n >= 1 << 10:
        return f"{n / (1 << 10):.1f} KiB"
    return f"{n} B"


def _linux_available_ram_bytes(meminfo_path=Path("/proc/meminfo")):
    """Read available system RAM in bytes from /proc/meminfo (MemAvailable, or MemFree+Buffers+Cached)."""
    text = meminfo_path.read_text(encoding="utf-8", errors="replace")
    fields = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            key = parts[0][:-1]
            if key in ("MemAvailable", "MemFree", "Buffers", "Cached"):
                with contextlib.suppress(ValueError):
                    unit = parts[2].lower() if len(parts) >= 3 else "kb"
                    fields[key] = int(parts[1]) * (1024 if unit == "kb" else 1)
    if "MemAvailable" in fields:
        return fields["MemAvailable"]
    if "MemFree" in fields:
        return fields["MemFree"] + fields.get("Buffers", 0) + fields.get("Cached", 0)
    return None


def _windows_available_ram_bytes():
    """Query available physical RAM in bytes on Windows via GlobalMemoryStatusEx (stdlib ctypes)."""

    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32),
            ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    kernel32 = getattr(getattr(ctypes, "windll", None), "kernel32", None)
    if kernel32 is None:
        return None
    status = _MemoryStatusEx(ctypes.sizeof(_MemoryStatusEx))
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return int(status.ullAvailPhys)


def _parse_macos_vm_stat(text, page_size=None):
    """Compute available RAM in bytes from macOS vm_stat output (free + inactive + speculative pages)."""
    if page_size is None:
        match = _VM_STAT_PAGE_SIZE.search(text)
        if match:
            page_size = int(match.group(1))
    if not page_size or page_size <= 0:
        return None
    pages = {}
    for line in text.splitlines():
        match = _VM_STAT_LINE.match(line.strip())
        if match:
            pages[match.group(1).strip().lower()] = int(match.group(2))
    avail_keys = ("pages free", "pages inactive", "pages speculative")
    if not any(key in pages for key in avail_keys):
        return None
    return sum(pages.get(key, 0) for key in avail_keys) * page_size


def _macos_available_ram_bytes():
    """Query available RAM in bytes on macOS via vm_stat (with sysctl hw.pagesize fallback)."""
    out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5, check=True).stdout
    page_size = None
    if not _VM_STAT_PAGE_SIZE.search(out):
        ps = subprocess.run(
            ["sysctl", "-n", "hw.pagesize"], capture_output=True, text=True, timeout=5, check=True
        ).stdout
        page_size = int(ps.strip())
    return _parse_macos_vm_stat(out, page_size=page_size)


def available_ram_bytes():
    """Best-effort available system RAM in bytes using stdlib only, or None if unavailable."""
    try:
        if sys.platform.startswith("linux"):
            return _linux_available_ram_bytes()
        if sys.platform == "win32":
            return _windows_available_ram_bytes()
        if sys.platform == "darwin":
            return _macos_available_ram_bytes()
    except Exception:
        return None
    return None


def _ram_plan(max_ram_gb):
    """Return (budget_bytes, safety_floor_bytes, initial_avail_bytes, source) for this batch."""
    if max_ram_gb == 0:
        return None, None, None, "disabled"
    avail = available_ram_bytes()
    if max_ram_gb is not None:
        return max(1, round(max_ram_gb * _GIB)), _RAM_SAFETY_FLOOR, avail, "override"
    if avail is None:
        return _FALLBACK_RAM_BUDGET, _RAM_SAFETY_FLOOR, None, "fallback"
    headroom = max(0, avail - _RAM_SAFETY_FLOOR)
    budget = max(_MIN_AUTO_RAM_BUDGET, min(_MAX_AUTO_RAM_BUDGET, avail // 2, headroom))
    return budget, _RAM_SAFETY_FLOOR, avail, "auto"


def _is_v11_name(name):
    """True when a torrent root name already ends in the Model Packing Standard v1.1 @<commit_12> suffix."""
    return isinstance(name, str) and bool(_V11_SUFFIX.search(name))


def _v1_hash(entry):
    """The 40-char v1 infohash of a client entry, or None for a v2-only torrent (e.g. a per-file swarm)."""
    v1 = entry.get("infohash_v1") if entry.get("infohash_v2") else (entry.get("infohash_v1") or entry.get("hash"))
    if isinstance(v1, str) and _HEX40.fullmatch(v1) and v1.strip("0"):
        return v1.lower()
    return None


def _is_junction(path):
    return getattr(os.path, "isjunction", None) is not None and os.path.isjunction(path)


def _is_link(path):
    return path.is_symlink() or _is_junction(path)


def _explicit_v11_infohash(status):
    """The explicit v1.1 twin infohash from GET /api/torrents/<old_v1> (v11Infohash / v11_infohash), or None."""
    if not isinstance(status, dict):
        return None
    for field in ("v11Infohash", "v11_infohash"):
        value = status.get(field)
        if isinstance(value, str) and _HEX40.fullmatch(value):
            return value.lower()
    return None


def _v11_infohash(status):
    """Extract the 40-char v1 infohash of the 1.1 twin from GET /api/torrents/<old_v1>, or None.

    Checks v11Infohash / v11_infohash first, then supersededBy (post-cutover). Callers always verify
    that the downloaded .torrent's info.name is <org>--<repo>@<commit_12>, so a 1.0 supersededBy is
    never mistaken for a 1.1 twin."""
    explicit = _explicit_v11_infohash(status)
    if explicit:
        return explicit
    if not isinstance(status, dict):
        return None
    value = status.get("supersededBy")
    if isinstance(value, str) and _HEX40.fullmatch(value):
        return value.lower()
    return None


def _expected_v11_name_ok(repo, new_name, status):
    """True when new_name matches Model Packing Standard v1.1 (<org>--<repo>@<commit_12>) for repo."""
    revision = status.get("revision") if isinstance(status, dict) else None
    if isinstance(revision, str) and _HEX40.fullmatch(revision):
        return new_name == packing_name(repo, revision)
    prefix = f"{repo_folder(repo)}@" if "/" in repo else f"{repo}@"
    return new_name.startswith(prefix) and len(new_name) == len(prefix) + 12 and _is_v11_name(new_name)


def _is_already_v11(old_v1, status):
    """True when old_v1 itself is already a Model Packing Standard v1.1 torrent according to status."""
    old_v1 = old_v1.lower()
    explicit = _explicit_v11_infohash(status)
    if explicit:
        return explicit == old_v1
    if isinstance(status, dict) and status.get("servedSpec") == "v1.1" and not status.get("supersededBy"):
        infohash = status.get("infohash")
        if isinstance(infohash, str) and infohash.lower() == old_v1:
            return True
    return False


def _v11_torrent_bytes(repo, old_v1, status, trackers, key=None):
    """Fetch the authoritative v1.1 .torrent from Pirate Face for old_v1, with this account's trackers.

    Resolves the twin infohash from GET /api/torrents/<old_v1>, downloads /api/torrents/<new_v1>.torrent,
    and validates its multi-file layout, info.name, and infohash."""
    twin_v1 = _v11_infohash(status)
    if not twin_v1 or twin_v1 == old_v1.lower():
        raise SeedError(f"{repo}: the site has not published a v1.1 twin for {old_v1} yet")
    raw = api.download(f"/api/torrents/{twin_v1}.torrent", key=key)
    if not raw:
        raise SeedError(f"{repo}: could not download the v1.1 .torrent ({twin_v1}) from {API}")
    try:
        new_name, new_v1, new_v2, _single = package.info(raw)
        decoded = lt.bdecode(raw)
    except RuntimeError as e:
        raise SeedError(f"{repo}: downloaded v1.1 .torrent ({twin_v1}) could not be read: {e}") from e
    info = decoded.get(b"info") if isinstance(decoded, dict) else None
    if not isinstance(info, dict) or b"files" not in info:
        raise SeedError(
            f"{repo}: the site's v1.1 .torrent ({twin_v1}) uses single-file layout; expected multi-file Packing v1.1"
        )
    if new_v1.lower() == old_v1.lower():
        raise SeedError(f"{repo}: the site's v1.1 .torrent has the same infohash as 1.0 ({old_v1})")
    if new_v1.lower() != twin_v1:
        raise SeedError(f"{repo}: downloaded v1.1 .torrent has infohash {new_v1}, expected {twin_v1}")
    if not _expected_v11_name_ok(repo, new_name, status):
        raise SeedError(f"{repo}: the site's mapped .torrent ({new_name!r}) is not a v1.1 twin yet")
    return package.with_trackers(raw, trackers), new_name, new_v1, new_v2


def _pad_files(data):
    """(bep47_pad_count, materialized_pads) from a .torrent's info.files.

    BEP 47 pad files (attr=p) are virtual zero-padding handled by BitTorrent clients and do not need
    to exist on disk. Any .pad/ entry without attr=p is deduplicated, checked for path safety and
    collisions, and returned as (rel_path, size)."""
    info = lt.bdecode(data)[b"info"]
    entries = info.get(b"files")
    if not isinstance(entries, list):
        return 0, []
    bep47_count = 0
    materialized = []
    seen_sizes = {}
    windows = os.name == "nt"
    for entry in entries:
        if b"p" in entry.get(b"attr", b""):
            bep47_count += 1
            continue
        raw_path = entry.get(b"path")
        if not isinstance(raw_path, list) or not raw_path:
            continue
        try:
            parts = [part.decode() for part in raw_path]
        except UnicodeDecodeError as e:
            raise torrent.Unsafe(f"pad path is not UTF-8: {raw_path!r}") from e
        if parts[0] != PAD_DIR:
            continue
        rel = "/".join(parts)
        if why := unsafe_path(rel, windows=windows):
            raise torrent.Unsafe(why)
        size = int(entry[b"length"])
        if size < 0:
            raise torrent.Unsafe(f"{rel}: negative pad file length")
        if rel in seen_sizes:
            if seen_sizes[rel] != size:
                raise torrent.Unsafe(f"{rel}: conflicting pad file sizes")
            continue
        seen_sizes[rel] = size
        materialized.append((rel, size))
    if problem := next(collisions([rel for rel, _ in materialized]), None):
        raise torrent.Unsafe(problem)
    return bep47_count, materialized


def _source_root(entry, save_dir, old_v1, key=None):
    """The on-disk root (folder or single file) of the 1.0 torrent in the client."""
    content_path = entry.get("content_path")
    if content_path:
        path = Path(content_path)
        if path.exists():
            return path
    name = entry.get("name")
    if name:
        path = save_dir / name
        if path.exists():
            return path
    old = api.download(f"/api/torrents/{old_v1}.torrent", key=key)
    if old:
        with contextlib.suppress(RuntimeError):
            old_name = package.info(old)[0]
            if "/" not in old_name and not unsafe_path(old_name, windows=os.name == "nt"):
                path = save_dir / old_name
                if path.exists():
                    return path
    raise SeedError(f"could not locate the 1.0 files on disk under {save_dir}")


def _verify_on_disk(repo, source_path, files):
    """Confirm every payload file named by the 1.1 .torrent exists on disk at source_path with matching size."""
    if source_path.is_file():
        if len(files) != 1:
            raise SeedError(f"{repo}: 1.0 is a single file ({source_path}), but the 1.1 .torrent lists {len(files)}")
        if not size_matches(source_path, files[0][1]):
            raise SeedError(f"{source_path} is missing or has the wrong size")
        return
    if not source_path.is_dir():
        raise SeedError(f"{source_path} does not exist on disk")
    for rel, size, _ in files:
        if not size_matches(source_path / rel, size):
            raise SeedError(f"{source_path / rel} is missing or has the wrong size")


class _CollisionError(Exception):
    """<save_dir>/<new_name> already holds files hardlinked/linked from another torrent/quant in save_dir."""


def _check_dest_root(save_dir, dest_root, source_path):
    """Validate that dest_root does not exist as a file or symlink/junction."""
    if _is_link(dest_root):
        try:
            resolved = dest_root.resolve(strict=True)
        except OSError:
            raise SeedError(f"{dest_root} already exists as a broken link; remove it first") from None
        if resolved == source_path.resolve(strict=True):
            raise SeedError(f"{dest_root} already exists as a directory link to {source_path}; remove it first")
        if resolved.is_dir() and resolved.parent == save_dir.resolve(strict=True):
            raise _CollisionError(
                f"{dest_root} is already linked to {resolved.name} (another torrent/quant in {save_dir}); "
                "move one quant to its own folder to dual-seed both"
            )
        raise SeedError(f"{dest_root} already exists as a link to {resolved}; remove it first")
    if dest_root.exists() and not dest_root.is_dir():
        raise SeedError(f"{dest_root} already exists as a file; remove or move it first")


def _nearest_existing_dir(dst_file, dest_root, save_dir):
    """Verify no ancestor between dest_root and dst_file is a link or file, and return the nearest existing dir."""
    ancestors = []
    cur = dst_file.parent
    while cur != save_dir and cur != cur.parent:
        ancestors.append(cur)
        cur = cur.parent
    nearest = save_dir
    for ancestor in reversed(ancestors):
        if _is_link(ancestor):
            raise SeedError(f"{ancestor} is a link under {dest_root}; remove it first")
        if ancestor.exists():
            if not ancestor.is_dir():
                raise SeedError(f"{ancestor} already exists as a file; remove or move it first")
            nearest = ancestor
    return nearest


def _same_inode(stat_a, stat_b):
    return stat_a.st_ino == stat_b.st_ino and stat_a.st_dev == stat_b.st_dev


def _plan_hardlinks(save_dir, dest_root, source_path, files, materialized_pads):
    """Plan hardlinks and any non-BEP-47 .pad/ files without touching disk.

    Verifies same-filesystem (st_dev) for every hardlink, reuses already-hardlinked files on the same
    inode, detects multi-quant collisions, and refuses foreign files or symlinks."""
    if not save_dir.is_dir():
        raise SeedError(f"save folder {save_dir} does not exist")
    _check_dest_root(save_dir, dest_root, source_path)

    to_link = []
    reused = []
    to_zero_pads = []

    single_source = source_path.is_file()
    for rel, _size, _ in files:
        src_file = source_path if single_source else source_path / rel
        src_real = src_file.resolve(strict=True)
        src_stat = src_real.stat()
        dst_file = dest_root / rel
        dst_dir = _nearest_existing_dir(dst_file, dest_root, save_dir)

        if _is_link(dst_file):
            raise SeedError(f"{dst_file} already exists as a link; remove it first")
        if dst_file.exists():
            if dst_file.is_dir():
                raise SeedError(f"{dst_file} already exists as a folder; remove or move it first")
            dst_stat = dst_file.stat()
            if _same_inode(dst_stat, src_stat):
                reused.append((src_real, dst_file))
                continue
            if dst_stat.st_nlink > 1:
                raise _CollisionError(
                    f"{dst_file} already exists (hardlinked to another torrent/quant in {save_dir}); "
                    "move one quant to its own folder to dual-seed both"
                )
            raise SeedError(f"{dst_file} already exists and is not hardlinked to {src_file}; remove or move it first")

        if src_stat.st_dev != dst_dir.stat().st_dev:
            raise SeedError(
                f"cannot hardlink {src_real} into {dest_root}: source and destination are on different filesystems"
            )
        to_link.append((src_real, dst_file))

    for pad_rel, pad_size in materialized_pads:
        dst_pad = dest_root / pad_rel
        dst_dir = _nearest_existing_dir(dst_pad, dest_root, save_dir)
        if _is_link(dst_pad):
            raise SeedError(f"{dst_pad} already exists as a link; remove it first")
        if dst_pad.exists():
            if dst_pad.is_dir() or not size_matches(dst_pad, pad_size):
                raise SeedError(f"{dst_pad} already exists with unexpected type or size; remove it first")
            continue
        src_pad = (source_path / pad_rel) if not single_source else None
        if src_pad is not None and size_matches(src_pad, pad_size):
            src_pad_real = src_pad.resolve(strict=True)
            if src_pad_real.stat().st_dev == dst_dir.stat().st_dev:
                to_link.append((src_pad_real, dst_pad))
                continue
        to_zero_pads.append((dst_pad, pad_size))

    return to_link, reused, to_zero_pads


def _apply_hardlinks(save_dir, dest_root, to_link, to_zero_pads):
    """Create planned hardlinks and any non-BEP-47 pad files. Returns a rollback callable that removes
    only the files and directories created by this call."""
    created_dirs = []
    created_files = []

    def ensure_dir(path):
        missing = []
        cur = path
        while cur != save_dir and cur != cur.parent and not cur.exists():
            missing.append(cur)
            cur = cur.parent
        for folder in reversed(missing):
            folder.mkdir()
            created_dirs.append(folder)

    def cleanup():
        for file_path in reversed(created_files):
            with contextlib.suppress(OSError):
                file_path.unlink(missing_ok=True)
        for folder in reversed(created_dirs):
            with contextlib.suppress(OSError):
                folder.rmdir()

    try:
        for src_real, dst_file in to_link:
            ensure_dir(dst_file.parent)
            try:
                dst_file.hardlink_to(src_real)
            except OSError as e:
                if e.errno == errno.EXDEV:
                    raise SeedError(
                        f"cannot hardlink {src_real} into {dest_root}: source and destination are on different filesystems"
                    ) from e
                raise SeedError(f"could not hardlink {dst_file} -> {src_real}: {e}") from e
            created_files.append(dst_file)
        pad_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        for dst_pad, pad_size in to_zero_pads:
            ensure_dir(dst_pad.parent)
            try:
                fd = os.open(dst_pad, pad_flags, 0o666)
            except OSError as e:
                raise SeedError(f"could not create pad file {dst_pad}: {e}") from e
            created_files.append(dst_pad)
            try:
                try:
                    os.ftruncate(fd, pad_size)
                finally:
                    os.close(fd)
            except OSError as e:
                raise SeedError(f"could not create pad file {dst_pad}: {e}") from e
    except BaseException:
        cleanup()
        raise
    return cleanup


def _repo_from_status(status):
    repo = status.get("repo") if isinstance(status, dict) else None
    return repo if isinstance(repo, str) and REPO_STRICT.fullmatch(repo) else None


def _index_client_torrents(rows):
    """Map every non-zero infohash/hash in a client.torrents() snapshot to its entry for O(1) lookups."""
    index = {}
    for row in rows:
        for field in ("hash", "infohash_v1", "infohash_v2"):
            value = row.get(field)
            if isinstance(value, str) and value and value.strip("0"):
                index[value.casefold()] = row
    return index


def _register_client_torrent(client_index, new_v1, new_v2, new_name, save_dir):
    """Record a newly added v1.1 torrent in client_index so later targets in the same run see it."""
    if client_index is None:
        return
    entry = {
        "hash": new_v2[:40] if new_v2 else new_v1,
        "infohash_v1": new_v1,
        "infohash_v2": new_v2 or "",
        "name": new_name,
        "save_path": str(save_dir),
        "content_path": str(Path(save_dir) / new_name),
        "progress": 1.0,
    }
    for key in (new_v1, new_v2, new_v2[:40] if new_v2 else None):
        if isinstance(key, str) and key and key.strip("0"):
            client_index[key.casefold()] = entry


def _entry_size(client_entry, api_row=None):
    """Best-known payload size in bytes from a client entry (preferred) or API row, or None."""
    for source, fields in (
        (client_entry, ("size", "total_size")),
        (api_row, ("size", "totalSize", "total_size")),
    ):
        if not isinstance(source, dict):
            continue
        for field in fields:
            value = source.get(field)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
    return None


def _client_v10_torrents(client, client_rows=None):
    """(entry, old_v1) for every non-v1.1 Pirate Face torrent in the client (both hybrid 1.0 and v1-only 1.0)."""
    found = []
    rows = client.torrents() if client_rows is None else client_rows
    for t in rows:
        content_name = Path(t["content_path"]).name if t.get("content_path") else None
        if _is_v11_name(t.get("name")) or _is_v11_name(content_name):
            continue
        old_v1 = _v1_hash(t)
        if not old_v1:
            continue  # v2-only torrent (e.g. a per-file swarm)
        try:
            trackers = client.trackers(t["hash"], timeout=5)
        except Exception:  # noqa: S112 - one torrent's tracker call must not stop the scan
            continue
        if clients.is_pirateface(trackers):
            found.append((t, old_v1))
    return found


def _targets_for_repo(client, repo, client_rows=None):
    """Find every Packing 1.0 torrent of repo currently in the client (handles pre- and post-cutover and quants)."""
    candidates = _client_v10_torrents(client, client_rows=client_rows)
    leaf = repo.split("/", 1)[1]
    folder_name = repo_folder(repo)
    ordered = [
        *(item for item in candidates if item[0].get("name") in (leaf, folder_name)),
        *(item for item in candidates if item[0].get("name") not in (leaf, folder_name)),
    ]
    matched, seen = [], set()
    for t, old_v1 in ordered:
        if old_v1 in seen:
            continue
        seen.add(old_v1)
        status = api.torrent_status(old_v1, timeout=15)
        if _repo_from_status(status) != repo:
            continue
        if _is_already_v11(old_v1, status):
            continue  # renamed v1.1 torrent already in the client
        matched.append((repo, repo, old_v1, status, _entry_size(t)))
    if not matched:
        raise SeedError(f"{client.name} has no Packing 1.0 torrent for {repo}")
    return matched


def _targets(client, key, repo, mine, client_rows=None, client_index=None):
    """(label, repo, old_v1, status, payload_size) tuples to dual-seed, sorted smallest payload first."""
    if mine:
        rows = api.my_torrents(key)
        if rows is None:
            raise SeedError(f"could not list your torrents from {API} (key rejected or site down)")
        items = []
        for row in rows:
            if isinstance(row, dict) and row.get("repo") and isinstance(row.get("infohash"), str):
                old_v1 = row["infohash"].lower()
                entry = client_index.get(old_v1) if client_index is not None else None
                items.append((row["repo"], row["repo"], old_v1, None, _entry_size(entry, row)))
    elif repo:
        items = _targets_for_repo(client, repo, client_rows=client_rows)
    else:
        items = [
            (t.get("name") or old_v1, None, old_v1, None, _entry_size(t))
            for t, old_v1 in _client_v10_torrents(client, client_rows=client_rows)
        ]
    items.sort(key=lambda item: (item[4] is None, item[4] or 0))
    return items


def _find_torrent(client, *infohashes, client_index=None):
    ids = [h for h in infohashes if isinstance(h, str) and h and h.strip("0")]
    if not ids:
        return None
    if client_index is not None:
        for h in ids:
            if (row := client_index.get(h.casefold())) is not None:
                return row
        return None
    return client.find(*ids)


def _has_torrent(client, v1, v2=None, client_index=None):
    ids = [h for h in (v1, v2, v2[:40] if v2 else None) if h and h.strip("0")]
    return _find_torrent(client, *ids, client_index=client_index) is not None


def _command_hint(repo, mine, limit, max_ram_gb):
    cmd = "pf seed --dual-seed"
    if repo:
        cmd += f" {repo}"
    elif mine:
        cmd += " --mine"
    if limit is not None:
        cmd += f" --limit {limit}"
    if max_ram_gb is not None:
        cmd += f" --max-ram-gb {max_ram_gb:g}"
    return cmd


def _print_dry_run(
    plan,
    source_path,
    old_v1,
    dest_root,
    new_name,
    new_v1,
    to_link,
    reused,
    bep47_pads,
    to_zero_pads,
    payload_bytes,
    est_ram,
    cumulative_ram,
):
    plan(f"keep 1.0 {source_path.name} ({old_v1}) active")
    plan(
        f"payload {_fmt_bytes(payload_bytes)}, est. client RAM +{_fmt_bytes(est_ram)} "
        f"(batch total {_fmt_bytes(cumulative_ram)})"
    )
    if to_link:
        extra = f", {len(reused)} already linked" if reused else ""
        plan(f"would hardlink {len(to_link)} file(s) into {dest_root}/ (same bytes, no copy{extra})")
        for src_real, dst_file in to_link[:_DRY_RUN_SAMPLE]:
            plan(f"  {dst_file} <- {src_real}")
        if len(to_link) > _DRY_RUN_SAMPLE:
            plan(f"  ... and {len(to_link) - _DRY_RUN_SAMPLE} more file(s)")
    else:
        plan(f"all {len(reused)} file(s) already hardlinked in {dest_root}/")
    if bep47_pads:
        plan(f"ignoring {bep47_pads} BEP 47 .pad/ entry(s) (virtual zero padding)")
    if to_zero_pads:
        plan(f"would create {len(to_zero_pads)} zero-filled .pad/ file(s) under {dest_root}/")
    plan(f"would add the v1.1 torrent {new_name} ({new_v1}) (recheck, then seed)")


def dual_seed_one(
    client,
    key,
    repo,
    old_v1,
    status=None,
    dry_run=False,
    *,
    client_index=None,
    before_add=None,
    cumulative_ram=0,
):
    """Add the v1.1 twin of one Packing 1.0 torrent, keeping the 1.0 torrent active.

    Returns a dict for the caller's summary. Nothing is created on disk or added to the client when
    dry_run is set, while every validation (completeness, server v1.1 mapping, file sizes, same-filesystem,
    hardlink collisions) still runs."""
    old_v1 = old_v1.lower()
    if status is None:
        status = api.torrent_status(old_v1, timeout=15)
    if not isinstance(status, dict):
        raise SeedError(f"{repo or old_v1}: could not find {old_v1} on {API} (is it listed?)")
    repo = repo or _repo_from_status(status)
    if not repo:
        raise SeedError(f"{old_v1}: could not find its repo on {API} (is it listed?)")

    def plan(what):
        print(f"    {repo}: {what}")

    # Fast-skip when this entry is already the v1.1 twin, or the server's explicit v1.1 twin is already in the client.
    explicit_v11 = _explicit_v11_infohash(status)
    if _is_already_v11(old_v1, status) or (
        explicit_v11 and _has_torrent(client, explicit_v11, client_index=client_index)
    ):
        plan(f"1.1 already in {client.name}: {explicit_v11 or old_v1}")
        return {"skipped": "already", "repo": repo}

    entry = _find_torrent(client, old_v1, client_index=client_index)
    if not entry or entry.get("progress") != 1:
        raise SeedError(
            f"{client.name} must hold {repo}'s 1.0 torrent complete. Run pf seed {repo}, let it finish, rerun"
        )

    trackers = api.trackers(key)
    data, new_name, new_v1, new_v2 = _v11_torrent_bytes(repo, old_v1, status, trackers, key=key)

    if _has_torrent(client, new_v1, new_v2, client_index=client_index):
        plan(f"1.1 already in {client.name}: {new_name} ({new_v1})")
        return {"skipped": "already", "repo": repo}

    try:
        files = torrent.files_in(data)
        bep47_pads, materialized_pads = _pad_files(data)
    except torrent.Unsafe as e:
        raise SeedError(f"{repo}'s v1.1 .torrent lists paths pf won't write: {e}") from e

    raw_save = entry.get("save_path")
    if not isinstance(raw_save, str) or not raw_save.strip():
        raise SeedError(f"{client.name} did not report a save folder for {repo} ({old_v1})")
    save_dir = Path(raw_save)
    source_path = _source_root(entry, save_dir, old_v1, key=key)
    _verify_on_disk(repo, source_path, files)

    dest_root = save_dir / new_name
    try:
        to_link, reused, to_zero_pads = _plan_hardlinks(save_dir, dest_root, source_path, files, materialized_pads)
    except _CollisionError as e:
        plan(f"skipped ({e})")
        return {"skipped": "collision", "repo": repo}

    payload_bytes = sum(size for _, size, _ in files)
    est_ram = estimate_ram_bytes(payload_bytes)
    if before_add is not None and (pause_reason := before_add(repo, payload_bytes, est_ram)):
        return {"paused": pause_reason, "repo": repo, "payload_bytes": payload_bytes, "est_ram_bytes": est_ram}

    if dry_run:
        _print_dry_run(
            plan,
            source_path,
            old_v1,
            dest_root,
            new_name,
            new_v1,
            to_link,
            reused,
            bep47_pads,
            to_zero_pads,
            payload_bytes,
            est_ram,
            cumulative_ram + est_ram,
        )
        return {"dry_run": True, "repo": repo, "payload_bytes": payload_bytes, "est_ram_bytes": est_ram}

    cleanup = _apply_hardlinks(save_dir, dest_root, to_link, to_zero_pads)
    try:
        recheck = client.add_paused_and_recheck(data, save_dir, new_v1)
    except clients.AlreadyPresent:
        # Added concurrently elsewhere: keep hardlinks if the existing torrent uses save_dir, else clean up.
        existing = client.find(new_v1, *((new_v2, new_v2[:40]) if new_v2 else ()))
        existing_save = existing.get("save_path") if isinstance(existing, dict) else None
        if not existing_save or Path(existing_save).resolve() != save_dir.resolve():
            cleanup()
        _register_client_torrent(client_index, new_v1, new_v2, new_name, existing_save or save_dir)
        plan(f"1.1 already in {client.name}: {new_name} ({new_v1})")
        return {"skipped": "already", "repo": repo}
    except BaseException as e:
        cleanup()
        if isinstance(e, RuntimeError):
            raise SeedError(f"{repo}: {e}") from e
        raise
    if recheck.value != "seeding":
        cleanup()
        raise SeedError(
            f"{repo}: the 1.1 torrent failed its recheck against the hardlinked bytes, and was left out; "
            "the 1.0 torrent is untouched"
        )
    _register_client_torrent(client_index, new_v1, new_v2, new_name, save_dir)
    return {
        "repo": repo,
        "new_name": new_name,
        "new_v1": new_v1,
        "payload_bytes": payload_bytes,
        "est_ram_bytes": est_ram,
    }


def _budget_pause_reason(label, next_est, est_ram_used, ram_budget):
    return (
        f"next torrent ({label}, est. +{_fmt_bytes(next_est)} RAM) would exceed "
        f"the {_fmt_bytes(ram_budget)} run RAM budget ({_fmt_bytes(est_ram_used)} used)"
    )


def _before_add_guard(ram_budget, est_ram_used, upgraded):
    """Callback checked inside dual_seed_one once exact payload size is known, before touching disk/client."""

    def _check(target_repo, _payload_bytes, next_est):
        if ram_budget is None:
            return None
        if upgraded and est_ram_used + next_est > ram_budget:
            return _budget_pause_reason(target_repo, next_est, est_ram_used, ram_budget)
        if not upgraded and next_est > ram_budget:
            print(
                f"    Note: {target_repo} (est. +{_fmt_bytes(next_est)} RAM) exceeds the "
                f"{_fmt_bytes(ram_budget)} run budget; allowing 1 torrent so this batch makes progress."
            )
        return None

    return _check


def _print_batch_guard(ram_budget, safety_floor, initial_avail, budget_source, limit):
    parts = []
    if budget_source == "disabled":
        parts.append("RAM guard disabled (--max-ram-gb 0)")
    elif budget_source == "override":
        detail = (
            f"--max-ram-gb; {_fmt_bytes(initial_avail)} available, floor {_fmt_bytes(safety_floor)}"
            if initial_avail is not None
            else "--max-ram-gb"
        )
        parts.append(f"RAM budget {_fmt_bytes(ram_budget)} ({detail})")
    elif budget_source == "auto":
        parts.append(
            f"RAM budget {_fmt_bytes(ram_budget)} "
            f"(auto from {_fmt_bytes(initial_avail)} available, floor {_fmt_bytes(safety_floor)})"
        )
    else:
        parts.append(f"RAM budget {_fmt_bytes(ram_budget)} (fallback; available RAM unavailable)")
    if limit is not None:
        parts.append(f"limit {limit}")
    print(f"    Batch guard: {'; '.join(parts)}")


def run(repo=None, mine=False, dry_run=False, limit=None, max_ram_gb=None):
    """Dual-seed one repo (or --mine, or the whole client), smallest payload first with RAM-headroom
    batching. Rechecks stay strictly sequential. Every failure is recorded and reported, so one bad
    torrent does not stop the others. Safe to rerun: torrents whose 1.1 twin is already in the client
    are skipped by infohash."""
    client = clients.v2_client_or_fail()
    if dry_run:
        key = read_key()
        if mine and not key:
            raise SeedError(f"set PIRATEFACE_KEY (from {API}/settings) to use --mine with --dry-run")
    else:
        key = user.load_key()
    client_rows = client.torrents()
    client_index = _index_client_torrents(client_rows)
    targets = _targets(client, key, repo, mine, client_rows=client_rows, client_index=client_index)
    what = "your listed v1-only torrents" if mine else (repo if repo else "your Packing 1.0 torrents")
    order_note = ", smallest first" if len(targets) > 1 else ""
    print(f"==> Dual-seeding {what} with their v1.1 twins ({len(targets)} found{order_note})")
    if mine:
        print(
            "    Note: --mine lists only your v1-only submissions from the site; "
            f"omit --mine to scan every Packing 1.0 torrent (including hybrid 1.0) in {client.name}."
        )
    if not targets:
        print("    Nothing to dual-seed.")
        return

    ram_budget, safety_floor, initial_avail, budget_source = _ram_plan(max_ram_gb)
    _print_batch_guard(ram_budget, safety_floor, initial_avail, budget_source, limit)

    done, already, collisions, problems = [], [], [], []
    est_ram_used = 0
    total_payload_bytes = 0
    pause_reason = None
    paused_for_low_ram = False
    remaining = 0

    for idx, (label, r, old_v1, status, known_size) in enumerate(targets):
        if limit is not None and len(done) >= limit:
            pause_reason = f"reached --limit {limit}"
            remaining = len(targets) - idx
            break
        if safety_floor is not None:
            live_avail = initial_avail if dry_run else available_ram_bytes()
            if live_avail is not None and live_avail < safety_floor:
                verb = "dropped below" if done else "is below"
                pause_reason = (
                    f"available system RAM ({_fmt_bytes(live_avail)}) {verb} "
                    f"the {_fmt_bytes(safety_floor)} safety floor"
                )
                paused_for_low_ram = True
                remaining = len(targets) - idx
                break
        if ram_budget is not None and done and known_size is not None:
            next_est = estimate_ram_bytes(known_size)
            if est_ram_used + next_est > ram_budget:
                pause_reason = _budget_pause_reason(label, next_est, est_ram_used, ram_budget)
                remaining = len(targets) - idx
                break

        try:
            result = dual_seed_one(
                client,
                key,
                r,
                old_v1,
                status=status,
                dry_run=dry_run,
                client_index=client_index,
                before_add=_before_add_guard(ram_budget, est_ram_used, len(done)),
                cumulative_ram=est_ram_used,
            )
        except SeedError as e:
            problems.append(f"{label}: {e}")
            continue
        except Exception as e:  # one client error must not stop the rest of the batch
            problems.append(f"{label}: {e}")
            continue
        if result.get("paused"):
            pause_reason = result["paused"]
            remaining = len(targets) - idx
            break
        if result.get("dry_run"):
            done.append(result)
            est_ram_used += result.get("est_ram_bytes", 0)
            total_payload_bytes += result.get("payload_bytes", 0)
        elif result.get("skipped") == "already":
            already.append(result)
        elif result.get("skipped") == "collision":
            collisions.append(result)
        else:
            done.append(result)
            est_ram_used += result.get("est_ram_bytes", 0)
            total_payload_bytes += result.get("payload_bytes", 0)

    if dry_run and done:
        print(
            f"    Estimated batch RAM impact: +{_fmt_bytes(est_ram_used)} across {len(done)} torrent(s) "
            f"({_fmt_bytes(total_payload_bytes)} payload)"
        )

    summary = (
        f"{len(done)} planned, {len(already)} already dual-seeded"
        if dry_run
        else f"{len(done)} dual-seeded, {len(already)} already dual-seeded"
    )
    if collisions:
        summary += f", {len(collisions)} skipped (collision)"
    if remaining:
        summary += f", {remaining} remaining"
    rows = [("model", summary)]
    if pause_reason:
        rows.append(("ram", f"+{_fmt_bytes(est_ram_used)} est. ({_fmt_bytes(total_payload_bytes)} payload)"))
        rows.append(("paused", f"would pause: {pause_reason}" if dry_run else pause_reason))
    if problems:
        rows.append(("problem", str(len(problems))))
    cmd_hint = _command_hint(repo, mine, limit, max_ram_gb)
    nxt = cmd_hint if (pause_reason or (dry_run and done)) else None
    if done or already or collisions or problems or pause_reason:
        ui.layer_block(rows, nxt)
    if pause_reason:
        if dry_run:
            print(
                f"    Dry-run stopped at batch boundary ({len(done)} planned, {remaining} remaining; {pause_reason}). "
                f"Run `{cmd_hint}` and re-run it after each batch to resume safely."
            )
        else:
            extra = " Free memory first, or pass --max-ram-gb 0 to disable the RAM guard." if paused_for_low_ram else ""
            print(
                f"    Paused: {len(done)} upgraded, {remaining} remaining ({pause_reason}). "
                f"Re-run `{cmd_hint}` to safely resume where you left off.{extra}"
            )
    if problems:
        print("    Could not dual-seed:")
        for line in problems[:MAX_PROBLEMS]:
            print(f"      {line}")
        if len(problems) > MAX_PROBLEMS:
            print(f"      ... and {len(problems) - MAX_PROBLEMS} more")
