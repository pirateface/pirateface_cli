"""Raw magnet/infohash targets: DHT-only, no site.

A magnet or a bare infohash never calls the site API, the rescue request, the cached index or Hugging Face.
The torrent is added to the shared libtorrent session (DHT is on by libtorrent's defaults), metadata is
waited for, the unsafe-path refusal is the same as the site path's, then every file is downloaded.
"""

import contextlib
import re
import time
import urllib.error
from pathlib import Path

import libtorrent as lt

from pirateface import config, ui
from pirateface.client import alerts
from pirateface.client.files import Unsafe, files_in, real_files
from pirateface.client.torrent_helpers import _wait_until
from pirateface.client.torrent_session import _get_session

MAGNET_RE = re.compile(r"magnet:\?", re.IGNORECASE)
INFOHASH_V1_RE = re.compile(r"[0-9a-fA-F]{40}")
INFOHASH_V2_RE = re.compile(r"[0-9a-fA-F]{64}")


def target_magnet(target):
    """A magnet URI for `target`, or None if it is not a magnet or a bare infohash."""
    t = (target or "").strip()
    if MAGNET_RE.match(t):
        try:
            lt.parse_magnet_uri(t)
        except RuntimeError:
            return None  # libtorrent refuses a bad magnet URI
        return t
    if INFOHASH_V1_RE.fullmatch(t):
        return f"magnet:?xt=urn:btih:{t.lower()}"
    if INFOHASH_V2_RE.fullmatch(t):
        return f"magnet:?xt=urn:btmh:1220{t.lower()}"
    return None


NOT_A_TARGET = (
    "{target} is neither a repo id (author/model), a valid magnet URI or a bare infohash (40-hex v1, 64-hex v2)"
)


def _wait_metadata(h):
    def _timeout():
        _get_session().remove_torrent(h)
        raise TimeoutError("no peer sent the file list in time")

    _wait_until(lambda: h.status().has_metadata, config.METADATA_TIMEOUT, _timeout, sleep=0.2)


def _wait_download(h, ti, real, total):
    """Block until every real file has its full bytes, showing the same status line the site path uses."""
    fs = ti.files()

    def progress():
        return h.file_progress(lt.torrent_handle.piece_granularity)

    if total == 0:
        return
    bar = ui.repo_progress(ti.name())
    last_received, last_change = -1, time.monotonic()
    try:
        while True:
            progress_now = progress()
            done = sum(min(progress_now[i], fs.file_size(i)) for i in real)
            finished = all(progress_now[i] >= fs.file_size(i) for i in real)
            files_done = sum(progress_now[i] >= fs.file_size(i) for i in real)
            st = h.status()
            if not finished:
                if st.errc.value():
                    raise RuntimeError(f"torrent error: {st.errc.message()}")
                if st.total_payload_download != last_received:
                    last_received, last_change = st.total_payload_download, time.monotonic()
                elif time.monotonic() - last_change > config.STALL_TIMEOUT:
                    raise TimeoutError(f"stalled for {config.STALL_TIMEOUT:.0f}s")
            bar.total, bar.n = total, done
            ui.set_status(
                bar,
                f"{files_done}/{len(real)} files · {done / 1e6:.1f}/{total / 1e6:.1f} MB · {st.download_rate / 1e6:.1f} MB/s",
            )
            if finished:
                return
            time.sleep(0.25)
    finally:
        bar.close()


def download(magnet, local_dir):
    atp = lt.parse_magnet_uri(magnet)
    atp.save_path = str(local_dir) if local_dir else "."
    atp.flags |= lt.torrent_flags.default_dont_download  # the refusal waits for metadata before any piece moves
    h = _get_session().add_torrent(atp)
    try:
        _wait_metadata(h)
        info = lt.bdecode(h.torrent_file().info_section())
        try:
            files_in(info)  # the decoded info dict: no re-encode, and the result is only used to refuse
        except Unsafe:
            _get_session().remove_torrent(h)
            raise
        ti = h.torrent_file()
        fs = ti.files()
        real = real_files(fs)
        total = sum(fs.file_size(i) for i in real)
        ui.banner(ti.name(), len(real), total, "the DHT")
        h.prioritize_files([4] * ti.num_files())
        h.prioritize_pieces([4] * ti.num_pieces())
        _wait_download(h, ti, real, total)
        alerts.flush_to_disk(h)
        print(Path(atp.save_path) / ti.name())
    finally:
        with contextlib.suppress(Exception):
            _get_session().remove_torrent(h)


def seed(magnet, folder):
    from pirateface.seed import clients, user

    try:
        qbt = clients.QBittorrent()
    except clients.LoginRefused as e:
        raise user.SeedError(str(e)) from e
    except (urllib.error.URLError, OSError) as e:
        raise clients.qbittorrent_unreachable() from e
    try:
        qbt.add_magnet(magnet, str(Path(folder)))
        hashes = lt.parse_magnet_uri(magnet).info_hashes
        wanted = {h for h in (str(hashes.v1).lower(), str(hashes.v2).lower()) if h and h.strip("0")}
        deadline = time.monotonic() + config.METADATA_TIMEOUT
        found = None
        while time.monotonic() < deadline:
            found = qbt.find(*wanted)
            # A magnet lists at once in metaDL (named by its hash); wait for metadata before rechecking.
            if found and str(found.get("state", "")).casefold() != "metadl":
                break
            time.sleep(1)
        if not found or str(found.get("state", "")).casefold() == "metadl":
            raise user.SeedError("qBittorrent did not resolve the magnet's metadata in time")
        qbt.call("torrents/recheck", {"hashes": found["hash"]})
    except (RuntimeError, OSError) as e:
        raise user.SeedError(str(e)) from e
    name = found["name"]
    print(f"==> {name} added to qBittorrent with the files in {folder}. It rechecks, then seeds.")
    print("    a magnet or infohash is seeded over the DHT only; the Pirate Face tracker adds no peers here.")
