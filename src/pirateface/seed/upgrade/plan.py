"""Candidate selection for pf seed --upgrade: what to upgrade and which client torrents are replaced."""

import http.client
from pathlib import Path

from pirateface._internal.files import size_matches
from pirateface.client import api, torrent
from pirateface.config import API
from pirateface.seed import clients, package
from pirateface.seed.clients.common import LoginRefused
from pirateface.seed.user import SeedError

from .models import NUDGE_CALL_TIMEOUT, NUDGE_TOTAL_BUDGET, _qbittorrent, _ScanBudget


def listed_v1(repo, infohash=None):
    """(.torrent bytes, name, v1 infohash) of the repo's listed v1-only torrent (or the one with that infohash, which
    the site redirects to its hybrid once upgraded), or None if it is already hybrid."""
    try:
        old = api.download(f"/api/torrents/{infohash}.torrent") if infohash else api.torrent_file(repo)
    except api.Unreachable as e:
        raise SeedError(f"could not reach {API}") from e
    if not old:
        raise SeedError(f"Pirate Face has no .torrent for {repo} you can use. See {API}/{repo}")
    name, v1, v2, single = package.info(old)
    if v2:
        print(f"==> {repo} is already hybrid. If you still seed its v1 torrent, switch with: pf seed --upgrade")
        return None
    if single:
        raise SeedError("this is a single-file torrent: its file already has one swarm")
    return old, name, v1


def complete_copy(qbt, repo, old, v1, name):
    """(qBittorrent entry, folder, files) of the torrent qBittorrent holds complete, every file there at its size."""
    entry = qbt.find(v1)
    if not entry or entry.get("progress") != 1:
        raise SeedError(f"{qbt.name} must hold {repo}'s torrent complete. Run pf seed {repo}, let it finish, rerun")
    folder = Path(entry["save_path"], name)
    try:
        files = torrent.files_in(old)
    except torrent.Unsafe as e:
        raise SeedError(f"{repo}'s listed .torrent lists paths pf won't write: {e}") from e
    for path, size, _ in files:
        if not size_matches(folder / path, size):
            raise SeedError(f"{folder / path} is missing or has the wrong size")
    return entry, folder, files


def replacement(qbt, t, timeout=15):
    """The site's record of a v1-only Pirate Face torrent in qBittorrent if it was replaced, else None."""
    if t.get("infohash_v2") or not clients.is_pirateface(qbt.trackers(t["hash"], timeout=timeout)):
        return None
    status = api.torrent_status(t.get("infohash_v1") or t["hash"], timeout=timeout)
    return (
        status
        if isinstance(status, dict) and status.get("status") == "superseded" and status.get("supersededBy")
        else None
    )


def _matching(torrents, name):
    """Only the client torrents worth nudging about: the one called name, if given."""
    if not isinstance(torrents, list):
        return []
    return [t for t in torrents if isinstance(t, dict) and (name is None or t.get("name") == name)]


def _superseded(qbt, torrent, budget):
    """One client entry's replaced record, or None. The per-call timeout is the budget's: the whole scan
    may not outlive NUDGE_TOTAL_BUDGET."""
    return replacement(qbt, torrent, timeout=budget.call_timeout(NUDGE_CALL_TIMEOUT))


def superseded_in_client(repo=None, name=None):
    """(entry, status) pairs of the v1-only Pirate Face torrents in qBittorrent that Pirate Face replaced,
    optionally only those called name (a repo's torrent) and only those for repo.
    Best-effort: client or site failures, or a spent budget, yield the pairs found so far — the
    nudge is a note, never a wait."""
    try:
        qbt = _qbittorrent()
        budget = _ScanBudget(NUDGE_TOTAL_BUDGET)
        torrents = _matching(qbt.torrents(timeout=budget.call_timeout(NUDGE_CALL_TIMEOUT)), name)
    except (SeedError, LoginRefused, RuntimeError, OSError, http.client.HTTPException, ValueError, KeyError):
        return []
    found = []
    for t in torrents:
        if budget.expired():
            break
        try:
            status = _superseded(qbt, t, budget)
        except (
            SeedError,
            LoginRefused,
            RuntimeError,
            KeyError,
            OSError,
            http.client.HTTPException,
            ValueError,
            TypeError,
        ):
            continue
        if not status:
            continue
        if repo is not None and status.get("repo") != repo:
            continue
        found.append((t, status))
    return found
