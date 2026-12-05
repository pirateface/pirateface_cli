"""Peer and stat introspection: progress thread and the download wait. Split from torrent.py."""

import time

import libtorrent as lt

from pirateface import ui
from pirateface.client.torrent.state import _handles, _lock, _wanted


def _show_status(repo_id, h, every=0.5, recent=3.0):
    """Sources = who sent bytes recently, not who is connected: the web seed reconnects per file and flickers."""
    sent = {}
    last_seen = {}
    bar = None
    while True:
        time.sleep(every)
        try:
            with _lock:
                wanted = list(_wanted.get(repo_id, ()))
                current = _handles.get(repo_id)
            # Stop if this handle was replaced (e.g. re-added after going finished).
            if current is not h:
                if bar is not None:
                    bar.close()
                return
            fs = h.torrent_file().files()
            progress = h.file_progress(lt.torrent_handle.piece_granularity)
            total = sum(fs.file_size(i) for i in wanted)
            done = sum(min(progress[i], fs.file_size(i)) for i in wanted)
            files_done = sum(progress[i] >= fs.file_size(i) for i in wanted)
            if not wanted or files_done == len(wanted):
                if bar is not None:
                    bar.close()
                    bar = None
                continue
            now = time.monotonic()
            for p in h.get_peer_info():
                conn = tuple(p.ip)
                if p.total_download > sent.get(conn, 0):
                    last_seen[(conn[0], p.connection_type != lt.peer_info.standard_bittorrent)] = now
                sent[conn] = p.total_download
            active = [web for (_, web), t in last_seen.items() if now - t < recent]
            label = ui.sources_label(any(active), active.count(False))
            if bar is None:
                bar = ui.repo_progress(repo_id)
            bar.total, bar.n = total, done
            ui.set_status(
                bar,
                f"{files_done}/{len(wanted)} files · {done / 1e6:.1f}/{total / 1e6:.1f} MB · {label} · {h.status().download_rate / 1e6:.1f} MB/s",
            )
        except Exception:
            # The handle can disappear while this thread is reading it; the download
            # thread reports real failures, so stop quietly here.
            if bar is not None:
                bar.close()
            return


def _wait_for_download(h, i, size, stall_timeout):
    """Block until file i has size bytes; fail on a torrent error or on no bytes arriving (a stall -- not
    on no piece finishing, which a slow but live swarm can exceed)."""
    last_received, last_change = -1, time.monotonic()
    while h.file_progress(lt.torrent_handle.piece_granularity)[i] < size:
        st = h.status()
        if st.errc.value():
            raise RuntimeError(f"torrent error: {st.errc.message()}")
        if st.total_payload_download != last_received:
            last_received, last_change = st.total_payload_download, time.monotonic()
        elif time.monotonic() - last_change > stall_timeout:
            raise TimeoutError(f"stalled for {stall_timeout:.0f}s")
        time.sleep(0.25)
