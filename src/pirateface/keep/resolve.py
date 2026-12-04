"""pf keep resolve: Pirate Face's witness record for the repo id, then its DHT pointer and the next step."""

import concurrent.futures
import json
import sys
import time
import urllib.parse

from pirateface.client import alerts
from pirateface.client.api_transport import _get
from pirateface.config import API
from pirateface.keep import ed25519, key, record

WARNING = "pointer from the DHT; anyone can write it; your download is checked against this infohash"
_RESOLVE_TIMEOUT = 60
_WITNESS_TIMEOUT = 10


def witness(repo):
    """The newest provenance entry Pirate Face holds for repo, with the files it saw: a dict, None for no record
    (a 400 for a bad id, no entries, or an answer that is not about this repo), or the reason it could not be read."""
    try:
        status, body = _get(f"{API}/api/provenance?repo={urllib.parse.quote(repo, safe='/')}", _WITNESS_TIMEOUT)
        answer = json.loads(body) if status < 400 else {}
        entries = answer.get("entries") if str(answer.get("repo", "")).lower() == repo else None
    except Exception:  # Unreachable, a body that is not JSON or not an object
        return f"could not reach {API}"
    newest = max(entries or [], key=lambda e: str(e.get("witnessedAt", "")), default=None)
    return newest and {**newest, "files": answer.get("files") or []}


def _print_witness(repo, w, files):
    from pirateface import ui

    if not isinstance(w, dict):
        print(f"no witness record for {repo} at Pirate Face" + (f" ({w})" if w else ""))
        return
    count = w.get("weightFiles")
    size = ui._mb(w["sizeBytes"]) if isinstance(w.get("sizeBytes"), int) else None
    facts = (f"revision {str(w.get('revision', ''))[:7]}", count is not None and f"{count} weight files", size)
    print(f"Published by {str(w.get('repoId') or repo).split('/')[0]} on Hugging Face")
    print(f"Witnessed by Pirate Face on {str(w.get('witnessedAt', ''))[:10]} ({', '.join(x for x in facts if x)})")
    for f in w["files"] if files else []:
        print(f"    {f.get('sha256', '-')}  {f.get('size', '-'):>12}  {f.get('path', '')}")


def resolve(args):
    from pirateface.client.torrent_session import _get_session

    repo = key.normalize(args.repo)
    public_key = ed25519.keypair(key.repo_seed(repo))[1]
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        pending = pool.submit(witness, repo)
        found = alerts.dht_get(_get_session(), public_key, key.SALT, _RESOLVE_TIMEOUT)
        w = pending.result()
    listed = record.entries(found[1], repo) if found else []
    for e in listed:
        e["magnet"] = record.magnet_of(e)
    if args.json:
        out = {"repo": repo, "witness": w if isinstance(w, dict) else None, "seq": found and found[0]}
        print(json.dumps({**out, "warning": WARNING, "t": listed}, indent=2))
        return 0 if listed else 1
    _print_witness(repo, w, args.files)
    if not listed:
        sys.stdout.flush()  # the witness block first, even when stdout is a pipe
        print(f"no pointer for {repo} on the DHT", file=sys.stderr)
        return 1
    from pirateface import ui

    print()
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
    magnet = listed[0]["magnet"]
    print("\nto fetch it and keep it findable:")
    print(f'    pf download "{magnet}"')
    print(f'    pf seed "{magnet}" FOLDER')
    print(f'    pf keep publish "{magnet}" --repo {repo}')
    return 0
