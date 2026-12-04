"""pf keep resolve: read the repo id's pointer and print each entry with its magnet."""

import json
import sys
import time

from pirateface.client import alerts
from pirateface.keep import ed25519, key, record

WARNING = "pointer from the DHT; anyone can write it; your download is checked against this infohash"
_RESOLVE_TIMEOUT = 60


def resolve(args):
    from pirateface.client.torrent_session import _get_session

    repo = key.normalize(args.repo)
    public_key = ed25519.keypair(key.repo_seed(repo))[1]
    found = alerts.dht_get(_get_session(), public_key, key.SALT, _RESOLVE_TIMEOUT)
    listed = record.entries(found[1], repo) if found else []
    if not listed:
        print(f"no pointer for {repo} on the DHT (looked for {_RESOLVE_TIMEOUT}s)", file=sys.stderr)
        return 1
    for e in listed:
        e["magnet"] = record.magnet_of(e)
    if args.json:
        print(json.dumps({"repo": repo, "seq": found[0], "warning": WARNING, "t": listed}, indent=2))
        return 0
    from pirateface import ui

    print(f"{repo}: {WARNING}")
    for e in listed:
        print()
        ui.aligned(
            [
                ("name", e.get("n")),
                ("size", ui._mb(e["sz"]) if "sz" in e else None),
                ("files", e.get("f")),
                ("published", time.strftime("%Y-%m-%d %H:%M", time.localtime(e["at"])) if "at" in e else None),
                ("note", e.get("note")),
                ("magnet", e["magnet"]),
            ]
        )
    return 0
