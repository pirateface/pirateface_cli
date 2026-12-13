"""pf restore: upload .torrent files to restore missing metadata on Pirate Face."""

import http.client
import sys
from pathlib import Path

import libtorrent as lt

from pirateface.client import api
from pirateface.config import API
from pirateface.seed import user


def _scrub(data):
    """A .torrent's info dict re-encoded on its own, or None when the bytes are not a .torrent this command
    can re-encode. The private tracker, comments and any other decoration is dropped before the file is
    uploaded: only the info that names the content goes to the site."""
    try:
        decoded = lt.bdecode(data)
    except Exception:
        return None
    if not isinstance(decoded, dict):
        return None
    info = decoded.get(b"info")
    if not isinstance(info, dict):
        return None
    try:
        return lt.bencode({b"info": info})
    except Exception:
        return None


def _collect(paths):
    seen, files = set(), []
    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            candidates = sorted(p.rglob("*.torrent"))
        elif p.is_file():
            candidates = [p]
        else:
            print(f"not found: {raw}", file=sys.stderr)
            continue
        for c in candidates:
            rp = c.resolve()
            if rp not in seen:
                seen.add(rp)
                files.append(c)
    return files


def _read_torrent(path):
    """The scrubbed info dict to upload, or None when this file cannot be sent. The reason is printed here,
    so the caller only counts the failure."""
    try:
        if user.torrent_oversize(path.stat().st_size):
            print(f"too large (>3 MB): {path}")
            return None
        data = path.read_bytes()
    except OSError as e:
        print(f"could not read {path}: {e.strerror or e}")
        return None
    data = _scrub(data)
    if data is None:
        print(f"skipped (not a valid .torrent): {path.name}")
    return data


def _send_torrent(key, path, data):
    """Upload one scrubbed .torrent and report the outcome; False when the file counted as a failure.

    An unreachable site stops the batch because nothing more can be sent. A response the client cannot read,
    or a body of the wrong shape, is a per-file failure so the rest of the batch still runs."""
    try:
        status, body = api.restore(key, data)
    except (OSError, http.client.HTTPException) as e:
        sys.exit(f"error: could not reach {API} ({getattr(e, 'reason', e)}); nothing more was sent")
    except ValueError as e:
        print(f"error (response unreadable): {path.name} - {e}")
        return False
    if not isinstance(body, dict):
        print(f"error (unexpected response): {path.name}")
        return False
    if status == 200:
        print(f"restored: {path.name} -> {body.get('repoId', '')} ({body.get('infohash', '')})")
    elif status == 404:
        print(f"not listed: {path.name}")
    elif status == 409:
        print(f"already has metadata: {path.name}")
    elif status in (401, 403):
        sys.exit(f"error: {body.get('error', 'authentication failed')}")
    else:
        print(f"error ({status}): {path.name} - {body.get('error', 'request failed')}")
        return False
    return True


def run(args):
    user.YES = args.yes
    files = _collect(args.paths)
    if not files:
        sys.exit("error: no .torrent files found")
    print(f"==> pf restore: {len(files)} .torrent file(s) will be uploaded to Pirate Face:")
    for p in files:
        print(f"    {p.name}")
    if not user.YES:
        try:
            answer = user.ask("    Type yes to upload: ")
        except user.SeedError as e:
            sys.exit(f"error: {e}")
        if answer.lower() not in ("yes", "y"):
            sys.exit("aborted: nothing was uploaded")
    try:
        key = user.load_key()
    except user.SeedError as e:
        sys.exit(f"error: {e}")

    failures = 0
    for path in files:
        data = _read_torrent(path)
        if data is None:
            failures += 1
            continue
        if not _send_torrent(key, path, data):
            failures += 1
    if failures:
        sys.exit(f"error: {failures} of {len(files)} .torrent file(s) could not be restored")
