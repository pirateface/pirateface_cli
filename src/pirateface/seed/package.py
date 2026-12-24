"""Model folder -> links in the seed folder; a .torrent's info, trackers and magnet."""

import contextlib
import errno
import os
import sys
import urllib.parse
from pathlib import Path

import libtorrent as lt

from pirateface import ui
from pirateface._internal.folders import repo_folder
from pirateface._internal.skip import is_skipped_dir, is_skipped_path
from pirateface.config import MAX_SUBMIT_FILES, SEEDS
from pirateface.listing import listing_problems, unsafe_path

HF_HUB = ("models--", "datasets--", "spaces--")


def _is_junction(p):
    """Windows directory junction or mount point, true on Windows. Other OSes have no junction concept."""
    return getattr(os.path, "isjunction", None) is not None and os.path.isjunction(p)


def _is_hex(name, lengths):
    # HF names LFS blobs by sha256 (64 hex) and small git blobs by sha1 (40 hex).
    return len(name) in lengths and all(c in "0123456789abcdef" for c in name.lower())


def _allowed_link(target, src):
    """True when a link inside src may be read through: its target stays inside src, or is a blob file of
    the Hugging Face hub repo src is a snapshot of. huggingface_hub >= 2.7 keeps blobs either in the classic
    per-repo <cache>/models--<repo>/blobs/<hash> or in the cache-wide shared store
    <cache>/blobs/<hash-prefix>/<hash>. Only actual blob files are accepted: a link to a prefix directory
    would otherwise let stage() walk into blobs belonging to other repos. Anything else is refused."""
    if target.is_relative_to(src):
        return True
    if not target.is_file() or not _is_hex(target.name, (40, 64)):
        return False

    model_dir = None
    for d in src.parents:
        if d.name.startswith(HF_HUB) and (d / "snapshots").is_dir():
            model_dir = d
            break
    if model_dir is None:
        return False
    try:
        src.relative_to(model_dir / "snapshots")
    except ValueError:
        return False

    parent = target.parent
    blobs = model_dir / "blobs"  # classic, one blobs folder per repo
    shared = model_dir.parent / "blobs"  # huggingface_hub >= 2.7, shared by every repo in the cache
    if parent == blobs:
        return True
    return parent.parent == shared and _is_hex(parent.name, (2,))


def seeds_folder(repo, v1):
    """The seed folder for a repo: author--model, as the Hugging Face cache names it, so two authors can
    publish models of the same name. An old <model> folder that already holds this same torrent keeps its
    place (its .torrent has this v1 infohash): nothing is renamed or moved, so a client seeding it is fine."""
    old, new = Path(repo.split("/")[1]), Path(repo_folder(repo))
    for tor in Path(SEEDS, old).glob("*.torrent"):
        with contextlib.suppress(Exception):  # unreadable or not a torrent: not this one
            if str(lt.torrent_info(tor.read_bytes()).info_hashes().v1) == v1:
                return old
    return new


class LinkError(Exception):
    pass


def link(target, dest):
    """Symlink dest to target; a hard link where symlinks need rights (Windows without Developer Mode).
    A real file already at dest is kept: it is the file itself, or one the torrent client downloaded."""
    if dest.exists() and not dest.is_symlink():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        dest.symlink_to(target)
    except FileExistsError:
        # dest already holds an entry (a symlink, or a real file). Not a rights problem.
        raise LinkError(f"{dest} already exists; remove it and rerun") from None
    except OSError:
        try:
            dest.hardlink_to(target)
        except OSError as e:
            raise LinkError(
                f"could not link {dest.name} ({e}). On Windows, turn on Developer Mode "
                "(Settings > System > For developers), or use an --out folder on the same drive as the model"
            ) from e


def check_listing(data, paths):
    """Raise LinkError if a listed torrent (paths: torrent.files_in) has a path this OS won't write or a symlink
    entry. Seeding links these paths into the seed folder and the torrent client writes them, so this runs before
    either. The checks themselves are in pirateface/listing.py, where the download path asks the same ones."""
    problems = listing_problems(data, paths)
    if problems:
        raise LinkError("Pirate Face's .torrent lists paths pf won't write:\n    " + "\n    ".join(problems[:20]))


def unportable(paths):
    """Why these torrent paths ("/"-separated) can't be downloaded as-is everywhere, or [].
    Names that differ only in case (file or folder) would overwrite each other on Windows and macOS,
    and names Windows can't store fail there. Both are refused, not renamed: renaming changes the files."""
    problems, seen = [], {}
    for rel in paths:
        if why := unsafe_path(rel):
            problems.append(why)
        parts = rel.split("/")
        for i in range(len(parts)):
            prefix = "/".join(parts[: i + 1])
            if seen.setdefault(prefix.casefold(), prefix) != prefix:
                problems.append(f"{prefix} and {seen[prefix.casefold()]}: names differ only in case")
    return list(dict.fromkeys(problems))


def clear_links(dest):
    """Remove the links an earlier run left under dest, and the folders that empties. Real files stay:
    dest can hold the user's files, or files their torrent client downloaded. A symlinked dir, junction
    or other link to a folder outside dest is never walked and never removed: it is left alone."""
    if not dest.is_dir() or dest.is_symlink() or _is_junction(dest):
        return
    dirs_seen = []
    for d, dirs, names in os.walk(dest, topdown=True, followlinks=False):
        dirs[:] = [x for x in dirs if not (Path(d, x).is_symlink() or _is_junction(Path(d, x)))]
        for n in names:
            p = Path(d, n)
            if p.is_symlink() or _is_junction(p):
                p.unlink()
        if Path(d) != dest:
            dirs_seen.append(Path(d))
    for d in reversed(dirs_seen):
        with contextlib.suppress(OSError):
            d.rmdir()


def _repeat_warning(src_root, chains, sizes):
    """One line on the folder whose repeats add the most, or None when no folder is packed under two paths.
    chains: as in stage(). sizes: {included path: bytes}."""
    packed, once = {}, {}  # {real folder: {a path it is packed under: bytes}}, {real file: bytes}
    for rel, size in sizes.items():
        path = Path(rel)
        once[chains[path.parent][-1], path.name] = size
        for folder in path.parents:
            under = packed.setdefault(chains[folder][-1], {})
            under[folder] = under.get(folder, 0) + size
    repeats = {real: sum(under.values()) - max(under.values()) for real, under in packed.items() if len(under) > 1}
    if not repeats:
        return None
    real = max(repeats, key=lambda r: (repeats[r], -len(r.parts)))
    extra = ui.size(sum(sizes.values()) - sum(once.values()))
    name = real.relative_to(src_root).as_posix()
    return f"Warning: folder links pack {name} under {len(packed[real])} paths; repeated files add {extra}."


def stage(src, dest):
    """Link the model files in src into dest. Returns (included paths, skipped paths)."""
    clear_links(dest)
    src_root = Path(src).resolve()
    included, skipped = [], []
    chains = {}  # {folder path: the real folders from src down to it}
    linked = 0  # paths reached through a link to a folder
    for d, dirs, names in os.walk(src, topdown=True, followlinks=True):
        # Links are followed (the HF cache is links), and a folder with several paths is listed under each. Only a
        # folder inside itself, as through a link back up the tree, is left out: that loop would never end.
        here, real = Path(d).relative_to(src), Path(d).resolve()
        above = chains.get(here.parent, ())
        is_loop = real in above
        through_link = real != src_root / here
        if through_link:
            # Folders that link to each other have a path for every order they can be visited in.
            linked += 1 if is_loop else 1 + len(names)  # a loop lists no files
            if linked > MAX_SUBMIT_FILES:
                raise LinkError(
                    f"links to folders add more than {MAX_SUBMIT_FILES} paths to this model, such as "
                    f"{here.as_posix()}. Remove the folder links the model does not need and rerun"
                )
        if is_loop:
            skipped.append(here.as_posix())
            dirs.clear()
            continue
        chains[here] = (*above, real)
        kept = []
        for n in dirs:
            p = Path(d, n)
            is_link = p.is_symlink() or _is_junction(p)
            if (is_link or through_link) and is_skipped_dir(p.relative_to(src).as_posix()):
                continue  # a skipped tree: left out, not refused
            if is_link and not _allowed_link(p.resolve(), src_root):
                raise LinkError(f"{p} links outside the model folder: {p.resolve()}")
            kept.append(n)
        dirs[:] = kept
        for n in names:
            full = Path(d, n)
            rel = full.relative_to(src).as_posix()
            if is_skipped_path(rel):
                skipped.append(rel)
                continue  # a skipped file: left out, not refused
            if (full.is_symlink() or _is_junction(full)) and not _allowed_link(full.resolve(), src_root):
                raise LinkError(f"{full} links outside the model folder: {full.resolve()}")
            included.append(rel)
    included.sort()
    problems = unportable(included)
    if problems:
        raise LinkError("rename or remove these files first:\n    " + "\n    ".join(problems[:20]))
    in_place = Path(src).resolve() == Path(dest).resolve()
    sizes = {}
    for rel in included:
        # src is dest: the files are already where the torrent is built from; linking would be self-links.
        if not in_place:
            link(Path(src, rel).absolute(), dest / rel)
        try:
            sizes[rel] = Path(dest, rel).stat().st_size
        except OSError as e:  # any other error comes up again when the file is hashed
            if e.errno == errno.ELOOP:
                raise LinkError(
                    f"{rel} goes through more links than this system can follow. "
                    "Remove some of the links on that path and rerun"
                ) from None
    if linked and (warning := _repeat_warning(src_root, chains, sizes)):
        print(warning, file=sys.stderr)
    return included, sorted(skipped)


def link_existing(src, dest, paths):
    """Link the files of a listed torrent that src already has. Returns how many."""
    if Path(src).resolve() == Path(dest).resolve():
        # src is dest: the files (or the links to them) are already where the client seeds from.
        return sum(1 for p in paths if Path(src, p).is_file())
    clear_links(dest)
    found = [p for p in paths if Path(src, p).is_file()]
    for p in found:
        link(Path(src, p).absolute(), dest / p)
    return len(found)


def with_trackers(data, trackers):
    """The same torrent (same infohash) announcing to these trackers."""
    t = lt.bdecode(data)
    t[b"announce"] = trackers[0].encode()
    t[b"announce-list"] = [[url.encode()] for url in trackers]
    return lt.bencode(t)


def info(data):
    """(name, v1 infohash, v2 infohash or None, single file?)"""
    ti = lt.torrent_info(data)
    v2 = ti.info_hashes().v2
    return ti.name(), str(ti.info_hashes().v1), None if v2.is_all_zeros() else str(v2), ti.num_files() == 1


def magnet(v1, v2, name=None, trackers=()):
    q = urllib.parse.quote
    m = f"magnet:?xt=urn:btih:{v1}" + (f"&xt=urn:btmh:1220{v2}" if v2 else "")
    if name:
        m += "&dn=" + q(name, safe="")
    return m + "".join("&tr=" + q(t, safe="") for t in trackers)
