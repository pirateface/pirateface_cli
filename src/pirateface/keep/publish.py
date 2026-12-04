"""pf keep publish: merge this torrent into the repo id's pointer, then put it, every 30 minutes unless --once."""

import sys
import tempfile
import time
from pathlib import Path

import libtorrent as lt

from pirateface import magnet
from pirateface.client import alerts
from pirateface.keep import ed25519, key, record

_REPUBLISH = 30 * 60  # DHT nodes drop an item after about 2 hours
_PUBLISH_GET_TIMEOUT = 30
_PUT_TIMEOUT = 60


def describe(target):
    """The entry for a .torrent file, magnet or infohash. A magnet's file list comes over the DHT when a peer
    sends it in time; otherwise the entry is the infohash and the magnet's name."""
    if target.lower().endswith(".torrent") and Path(target).is_file():
        try:
            ti = lt.torrent_info(target)
        except RuntimeError as err:  # libtorrent's error for a file it cannot parse
            raise ValueError(f"{target} is not a valid .torrent file: {err}") from err
        e = record.from_torrent_info(ti)
    elif m := magnet.target_magnet(target):
        try:
            with magnet.with_metadata(m, tempfile.gettempdir()) as h:
                e = record.from_torrent_info(h.torrent_file())
        except TimeoutError:
            print("no peer sent the file list in time: publishing the infohash and name only", file=sys.stderr)
            atp = lt.parse_magnet_uri(m)
            hashes = atp.info_hashes
            e = {
                "ih": str(hashes.v1) if hashes.has_v1() else None,
                "ih2": str(hashes.v2) if hashes.has_v2() else None,
                "n": atp.name or None,
            }
    else:
        raise ValueError(
            f"{target} is neither a .torrent file, a magnet:? URI or a bare infohash (40-hex v1, 64-hex v2)"
        )
    e["at"] = int(time.time())
    if e.get("n"):
        e["n"] = e["n"][: record.MAX_NAME]  # readers drop an entry with a longer name
    return {k: v for k, v in e.items() if v is not None}


def _publish_round(session, repo, keys, entry):
    found = alerts.dht_get(session, keys[1], key.SALT, _PUBLISH_GET_TIMEOUT)
    value = record.merge(found[1] if found else b"", repo, entry)
    stored = alerts.dht_put(session, *keys, value, key.SALT, _PUT_TIMEOUT)
    if not stored or not stored[1]:
        print(f"{key.target(keys[1])}  not stored: no DHT node answered", flush=True)
        return False
    print(f"{key.target(keys[1])}  seq {stored[0]}  stored on {stored[1]} nodes", flush=True)
    return True


def publish(args):
    from pirateface.client.torrent_session import _get_session

    repo = key.normalize(args.repo)
    if args.note and len(args.note) > record.MAX_NOTE:
        raise ValueError(f"--note is {len(args.note)} characters; {record.MAX_NOTE} at most")
    session, keys = _get_session(), ed25519.keypair(key.repo_seed(repo))
    entry = describe(args.target)
    if args.note:
        entry["note"] = args.note
    while True:
        stored = _publish_round(session, repo, keys, entry)
        if args.once:
            return 0 if stored else 1
        time.sleep(_REPUBLISH)
