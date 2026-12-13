"""Downloading a plan's files: the download path's selective-file machinery, aimed at the Smart Seeding
directory. Each model's torrent is added to the shared libtorrent session with the session's save path
pointed at the Smart Seeding directory, only the plan's selected files are prioritised, and the handle stays
open so the session seeds what was downloaded."""

import contextlib
import re
from pathlib import Path

import libtorrent as lt

from pirateface import config, ui
from pirateface.client import alerts, api
from pirateface.client.files import Unsafe, _file_index, files_in
from pirateface.client.torrent.helpers import _pieces_for, _wait_until
from pirateface.client.torrent.session import _get_session
from pirateface.magnet import _wait_download

_V1 = re.compile(r"[0-9a-f]{40}")
_V2 = re.compile(r"[0-9a-f]{64}")

# A trickle (a few KB/s on a multi-GB file) must not block the sequential plan loop for days.
# Once a fetch has run for MIN_RATE_WINDOW, an average sustained rate below MIN_RATE_BPS counts as a stall;
# the deadline is generous and exists so a stuck swarm cannot hold the loop indefinitely.
MIN_RATE_WINDOW = 5 * 60
MIN_RATE_BPS = 20 * 1024
DEADLINE_SECONDS = 12 * 3600


class FetchError(Exception):
    """One model's files could not be fetched this cycle: a bad infohash, no peer sent the file list in
    time, a torrent errored, or the swarm stalled. Nothing held is deleted; the plan is asked again."""


def _magnet(infohash):
    if _V1.fullmatch(infohash):
        return f"magnet:?xt=urn:btih:{infohash}"
    if _V2.fullmatch(infohash):
        return f"magnet:?xt=urn:btmh:1220{infohash}"
    raise FetchError(f"{infohash} is not a v1 (40-hex) or v2 (64-hex) infohash")


def _torrent_params(model):
    """Add-torrent params for one plan model: the site's public trackers, plus the site's .torrent when
    it is listed there so the commit-pinned web seed and file list are known without waiting on a peer."""
    atp = lt.parse_magnet_uri(_magnet(model.infohash))
    atp.trackers = list(api.TRACKERS)
    try:
        data = api.torrent_file(model.repo_id)
    except api.Unreachable:
        data = None
    if data:
        with contextlib.suppress(RuntimeError):
            ti = lt.torrent_info(data)
            hashes = ti.info_hashes()
            if str(hashes.v1) == model.infohash or (hashes.has_v2() and str(hashes.v2) == model.infohash):
                atp.ti = ti
    return atp


def fetch_model(model, files, fleet_dir, handles):
    """Download the model's selected files into the Smart Seeding directory; the shared session seeds them from
    there. `handles` maps infohash to the open handle, so several models on one swarm share it. Returns
    (the torrent's folder name under the Smart Seeding directory, the files placed). Raises FetchError when this
    cycle cannot get every byte; files already on disk from an earlier attempt are re-checked by
    libtorrent, not rewritten, and a mid-download failure carries the files that did arrive."""
    h = handles.get(model.infohash)
    if h is None:
        atp = _torrent_params(model)
        atp.save_path = str(fleet_dir)
        atp.flags |= lt.torrent_flags.default_dont_download
        h = _get_session().add_torrent(atp)
        handles[model.infohash] = h

        def _no_metadata():
            _get_session().remove_torrent(h)
            handles.pop(model.infohash, None)
            raise FetchError(f"{model.repo_id}: no peer sent the file list in time")

        _wait_until(lambda: h.status().has_metadata, config.METADATA_TIMEOUT, _no_metadata, sleep=0.2)
        try:
            files_in(lt.bdecode(h.torrent_file().info_section()))  # the refusal every download path shares
        except Unsafe as e:
            _get_session().remove_torrent(h)
            handles.pop(model.infohash, None)
            raise FetchError(f"{model.repo_id}: {e}") from e
    ti = h.torrent_file()
    pairs = []
    for file in files:
        i = _file_index(ti, file.path)
        if i is None:
            print(f"[pirateface] smart-seed: {model.repo_id} has no file {file.path} in its torrent; skipped")
            continue
        pairs.append((file, i))
    if not pairs:
        raise FetchError(f"{model.repo_id}: none of the plan's files are in its torrent")
    indices = [i for _, i in pairs]
    wanted = [0] * ti.num_files()
    for i in indices:
        wanted[i] = 4
    h.prioritize_files(wanted)
    h.prioritize_pieces(_pieces_for(ti, indices))
    total = sum(ti.files().file_size(i) for i in indices)
    ui.banner(model.repo_id, len(indices), total, "the Smart Seeding plan")
    try:
        _wait_download(
            h,
            ti,
            indices,
            total,
            min_rate_bps=MIN_RATE_BPS,
            min_rate_window=MIN_RATE_WINDOW,
            deadline_seconds=DEADLINE_SECONDS,
        )
    except (RuntimeError, TimeoutError) as e:
        # A stall or an error mid-download: whatever is already whole stays on disk and is recorded, so
        # the next attempt re-checks it instead of starting over. Unprioritize the rest first: a stalled
        # handle left at priority 4 keeps requesting and buffering partial pieces in anonymous RAM across
        # plan rotations.
        with contextlib.suppress(Exception):
            h.prioritize_files([0] * ti.num_files())
            h.prioritize_pieces([0] * ti.num_pieces())
        progress = h.file_progress(lt.torrent_handle.piece_granularity)
        fs = ti.files()
        placed = tuple(file for file, i in pairs if progress[i] >= fs.file_size(i))
        placed_paths = {file.path for file in placed}
        partials = []
        for file, _i in pairs:
            if file.path in placed_paths:
                continue
            partial_file = Path(fleet_dir) / ti.name() / file.path
            try:
                size = partial_file.stat().st_size
            except OSError:
                size = 0
            if size > 0:
                partials.append((file, size))
        error = FetchError(f"{model.repo_id}: {e}; {len(placed)} of {len(pairs)} files are on disk")
        error.torrent_name = ti.name()
        error.placed = placed
        error.partials = tuple(partials)
        raise error from e
    alerts.flush_to_disk(h)
    return ti.name(), tuple(file for file, _ in pairs)
