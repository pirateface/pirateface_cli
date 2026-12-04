"""pf keep resolve: Pirate Face's witness record for the repo id, then its DHT pointer and the next step."""

import json
import sys
import time
import urllib.parse

from pirateface.client import alerts
from pirateface.client.api_models import Unreachable
from pirateface.client.api_transport import _get
from pirateface.config import API
from pirateface.keep import ed25519, key, record

WARNING = "pointer from the DHT; anyone can write it; your download is checked against this infohash"
_RESOLVE_TIMEOUT = 60
_WITNESS_TIMEOUT = 10
_WITHHELD = "Pirate Face withholds this model."


def witness(repo):
    """Pirate Face's answer for repo: {"entry": its newest witness entry or None, "files", "filesTruncated",
    "withheld"}, or the reason it could not be read. A 400 for a bad id and an answer that is not about this repo
    (a site without ?repo= answers with its whole feed) are no record."""
    url = f"{API}/api/provenance?" + urllib.parse.urlencode({"repo": repo, "limit": 1})
    try:
        status, body = _get(url, _WITNESS_TIMEOUT)
        answer = json.loads(body) if status < 400 else {}
    except (Unreachable, ValueError):  # no answer; a body that is not JSON (JSONDecodeError, UnicodeDecodeError)
        return f"could not reach {API}"
    if not isinstance(answer, dict) or str(answer.get("repo", "")).lower() != repo:
        answer = {}
    entries = answer.get("entries") if isinstance(answer.get("entries"), list) else []
    files = answer.get("files") if isinstance(answer.get("files"), list) else []
    return {
        "entry": next((e for e in entries if isinstance(e, dict)), None),
        "files": [f for f in files if isinstance(f, dict)],
        "filesTruncated": answer.get("filesTruncated") is True,
        "withheld": answer.get("withheld") is True,
    }


def _print_witness(repo, w, files):
    from pirateface import ui

    e = w["entry"] if isinstance(w, dict) else None
    if not e:
        print(f"no witness record for {repo} at Pirate Face" + (f" ({w})" if isinstance(w, str) else ""))
        return
    sizes = [f.get("size") for f in w["files"]]
    known = sum(n for n in sizes if isinstance(n, int))
    some = "at least " if w["filesTruncated"] else ""
    count = f"{some}{len(sizes)} file" + ("" if len(sizes) == 1 else "s")
    total = ("at least " if some or None in sizes else "") + ui._mb(known)
    facts = (f"revision {str(e.get('revision', ''))[:7]}", *((count, total) if sizes else ()))
    print(f"Published by {str(e.get('repoId') or repo).split('/')[0]} on Hugging Face")
    print(f"Witnessed by Pirate Face on {str(e.get('witnessedAt', ''))[:10]} ({', '.join(facts)})")
    for f in w["files"] if files else []:
        n = "?" if f.get("size") is None else f["size"]
        print(f"    {f.get('sha256', '-')}  {n:>12}  {f.get('path', '')}")
    if files and w["filesTruncated"]:
        print("    (list truncated)")


def resolve(args):
    from pirateface.client.torrent_session import _get_session

    repo = key.normalize(args.repo)
    w = witness(repo)
    withheld = isinstance(w, dict) and w["withheld"]
    shown = w if isinstance(w, dict) else None
    if withheld:  # pending an owner decision: a model Pirate Face withholds gets no DHT lookup and no magnet
        if args.json:
            print(json.dumps({"repo": repo, "witness": shown, "withheld": True}, indent=2))
            return 1
        if w["entry"]:
            _print_witness(repo, w, args.files)
        print(_WITHHELD)
        return 1
    public_key = ed25519.keypair(key.repo_seed(repo))[1]
    found = alerts.dht_get(_get_session(), public_key, key.SALT, _RESOLVE_TIMEOUT)
    listed = record.entries(found[1], repo) if found else []
    for e in listed:
        e["magnet"] = record.magnet_of(e)
    if args.json:
        out = {"repo": repo, "witness": shown, "withheld": False, "seq": found and found[0]}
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
