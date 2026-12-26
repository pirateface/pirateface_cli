"""A .torrent's file list: the paths it names, its size, and BEP 19 web seeds.

Pure listing logic shared by the download side (client/torrent.py) and the seeding side
(client/api.py, seed/upgrade.py, seed/from_cache.py, seed/per_file/files.py). A caller that has
decoded the info dict does not re-encode it.
"""

import os
import urllib.parse

import libtorrent as lt

from pirateface.listing import info_problems, unsafe_path

PAD_DIR = ".pad"  # pad bytes a creator wrote out by hand, without attr=p to say so


class Unavailable(Exception):
    pass


class Unsafe(Unavailable):
    """The torrent lists a path this client will not write: one that leaves the torrent's own folder, or a
    name this OS cannot store."""


class NotInTorrent(Unavailable):
    """The torrent's file list does not include this file: the swarm carries only part of the repo."""


def web_seed_url(torrent, path_in_torrent):
    """BEP 19: a base ending in "/" gets the file's path appended; otherwise it is the file itself."""
    seeds = torrent.get(b"url-list") or []
    raw = seeds if isinstance(seeds, bytes) else seeds[0] if isinstance(seeds, list) and seeds else b""
    if not isinstance(raw, bytes):
        return None
    try:
        seed = raw.decode()
    except UnicodeDecodeError:
        return None
    if not seed or any(ord(c) < 32 for c in seed):
        return None
    try:
        parts = urllib.parse.urlsplit(seed)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    return seed + urllib.parse.quote(path_in_torrent) if seed.endswith("/") else seed


def real_files(fs):
    """The indices of fs's files, BEP 47 pad files left out."""
    return [i for i in range(fs.num_files()) if not fs.file_flags(i) & fs.flag_pad_file]


def _relative(ti, i):
    """The entry's path inside the torrent's folder (libtorrent prefixes the torrent name, and on Windows
    returns backslashes). The single place a torrent path becomes a relative one."""
    fs = ti.files()
    path = fs.file_path(i).replace(os.sep, "/")
    return path.split("/", 1)[1] if fs.num_files() > 1 and "/" in path else path


def _file_index(ti, filename):
    fs = ti.files()
    for i in range(fs.num_files()):
        if _relative(ti, i) == filename:
            return i
    return None


def _torrent_and_info(data):
    """(torrent dict, info dict) of a .torrent's bytes or of its decoded info dict, whose torrent dict is empty."""
    if isinstance(data, dict):
        return {}, data
    torrent = lt.bdecode(data)
    if not isinstance(torrent, dict) or not isinstance(torrent.get(b"info"), dict):
        raise Unsafe("the torrent metadata is malformed")
    return torrent, torrent[b"info"]


def _torrent_names(info):
    """(effective name, raw name): libtorrent and most clients prefer name.utf-8 over name, so both are validated."""
    raw_name = info.get(b"name")
    if not isinstance(raw_name, bytes):
        raise Unsafe("the torrent's name is missing or not bytes")
    try:
        name = raw_name.decode()
    except UnicodeDecodeError as e:
        raise Unsafe(f"the torrent's name is not UTF-8: {raw_name[:80]!r}") from e
    if b"name.utf-8" not in info:
        return name, name
    raw_utf8 = info.get(b"name.utf-8")
    if not isinstance(raw_utf8, bytes):
        raise Unsafe("the torrent's name.utf-8 is not bytes")
    try:
        utf8_name = raw_utf8.decode()
    except UnicodeDecodeError as e:
        raise Unsafe(f"the torrent's name.utf-8 is not UTF-8: {raw_utf8[:80]!r}") from e
    return utf8_name, name


def _is_length(value):
    return type(value) is int and value >= 0


def _single_file(name, raw_name, info):
    """(effective path, raw path, size) of the one file of a torrent without a file list."""
    length = info.get(b"length")
    if not _is_length(length):
        raise Unsafe(f"{name}: the torrent has no file list this client can read")  # BEP 52 v2 only or malformed
    return name, raw_name, length


def _path_parts(name, f, key=b"path"):
    """The decoded path components of one entry of the torrent's file list."""
    raw_path = f.get(key)
    if not isinstance(raw_path, list) or not all(isinstance(part, bytes) for part in raw_path):
        raise Unsafe(f"{name}: a file in the torrent has a malformed path")
    try:
        parts = [part.decode() for part in raw_path]
    except UnicodeDecodeError as e:
        raise Unsafe(f"{name}: refusing {raw_path!r}: a path that is not UTF-8") from e
    if not parts:
        raise Unsafe(f"{name}: a file in the torrent has no path")
    return parts


def _listed_file(name, f):
    """(effective path, raw path, size) of one entry of the torrent's file list, or None for a pad file."""
    if not isinstance(f, dict):
        raise Unsafe(f"{name}: a file entry in the torrent is malformed")
    attr = f.get(b"attr", b"")
    if not isinstance(attr, bytes):
        raise Unsafe(f"{name}: a file entry has invalid attributes")
    if b"p" in attr:
        return None
    raw_parts = _path_parts(name, f, b"path")
    eff_parts = _path_parts(name, f, b"path.utf-8") if b"path.utf-8" in f else raw_parts
    if eff_parts[0] == PAD_DIR and raw_parts[0] == PAD_DIR:
        return None  # a pad folder written out by hand, without attr=p to say so
    length = 0 if b"l" in attr and b"length" not in f else f.get(b"length")
    if not _is_length(length):
        raise Unsafe(f"{name}: a file in the torrent has a malformed length")
    return "/".join(eff_parts), "/".join(raw_parts), length


def _listed_files(name, info):
    """(effective path, raw path, size) of each file in the torrent's file list, pad files left out."""
    raw_files = info.get(b"files")
    if not isinstance(raw_files, list):
        raise Unsafe(f"{name}: the torrent's file list is malformed")
    listed = (_listed_file(name, f) for f in raw_files)
    return [entry for entry in listed if entry is not None]


def files_in(data):
    """(path, size, web seed URL or None) for each file in a .torrent, BEP 47 pad files left out.

    Refuses with Unsafe -- naming the offending path -- a listing this client cannot write as given. Every
    torrent path becomes a path on disk here, so a caller never has to check one again.

    `data` is a .torrent's bytes or its decoded info dict: a caller that already decoded the info (the
    download gate does, from the handle) needs no round trip. An info dict carries no BEP 19 web seed, so
    the third element is None.
    """
    torrent, info = _torrent_and_info(data)
    name, raw_name = _torrent_names(info)
    single = b"files" not in info
    entries = [_single_file(name, raw_name, info)] if single else _listed_files(name, info)
    eff_paths = [p for p, _, _ in entries]
    raw_paths = [rp for _, rp, _ in entries]
    why = (
        unsafe_path(name)
        or (unsafe_path(raw_name) if raw_name != name else None)
        or next(iter(info_problems(info, eff_paths)), None)
        or (next(iter(info_problems(info, raw_paths)), None) if raw_paths != eff_paths else None)
    )
    if why:
        raise Unsafe(f"{name}: refusing {why}")
    return [(p, size, web_seed_url(torrent, name if single else f"{name}/{p}")) for p, _, size in entries]
