"""pf keep: a pointer to a model's torrent on the DHT, found by its repo id alone (BEP 44 mutable item).

The key is derived from the repo id, so anyone who knows the id can read the pointer, and anyone can write it.
The pointer only says where to look: the torrent client checks every piece against the infohash it names.
No server is involved, and nothing is added to qBittorrent or downloaded.
"""

import hashlib
import hmac
import json
import re
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

import libtorrent as lt

from pirateface import magnet
from pirateface._regex import REPO_STRICT
from pirateface.client import alerts
from pirateface.client.files import real_files

SALT = b"pf-keep/v1"
_KEY_INFO = b"pirateface/keep/v1"
_HF = "https://huggingface.co/"
_MAX_VALUE = 1000  # BEP 44's limit on the bencoded value
_MAX_ENTRIES = 4
_MAX_NOTE = 80
_REPUBLISH = 30 * 60  # DHT nodes drop an item after about 2 hours
_PUBLISH_GET_TIMEOUT = 30
_RESOLVE_TIMEOUT = 60
_PUT_TIMEOUT = 60
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_WARNING = "pointer from the DHT; anyone can write it; your download is checked against this infohash"

# Ed25519 (RFC 8032): only the public key is computed here; libtorrent signs with the expanded secret key.
_P = 2**255 - 19
_D = -121665 * pow(121666, -1, _P) % _P
_BASE = (
    15112221349535400772501151409588531511454012693041857206046113283949847762202,
    46316835694926478169428394003475163141307993866256225615783033603165251855960,
)


def _point_add(p, q):
    a = (p[1] - p[0]) * (q[1] - q[0]) % _P
    b = (p[1] + p[0]) * (q[1] + q[0]) % _P
    c = 2 * p[3] * q[3] * _D % _P
    d = 2 * p[2] * q[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _public_key(scalar):
    acc, add = (0, 1, 1, 0), (_BASE[0], _BASE[1], 1, _BASE[0] * _BASE[1] % _P)
    while scalar:
        if scalar & 1:
            acc = _point_add(acc, add)
        add, scalar = _point_add(add, add), scalar >> 1
    z = pow(acc[2], -1, _P)
    x, y = acc[0] * z % _P, acc[1] * z % _P
    return (y | (x & 1) << 255).to_bytes(32, "little")


def keypair(seed):
    """(64-byte expanded secret key as libtorrent wants it, 32-byte public key) for a 32-byte Ed25519 seed."""
    h = bytearray(hashlib.sha512(seed).digest())
    h[0] &= 248
    h[31] &= 63
    h[31] |= 64
    return bytes(h), _public_key(int.from_bytes(h[:32], "little"))


def normalize(repo):
    """author/model as the key sees it, or ValueError."""
    r = repo.strip()
    if r.lower().startswith(_HF):
        r = r[len(_HF) :]
    r = r.strip("/").lower()
    if not REPO_STRICT.fullmatch(r):
        raise ValueError(f"{repo} is not a repo id (author/model)")
    return r


def repo_seed(repo):
    """HKDF-SHA256 (RFC 5869, no salt) of the normalized repo id: the same 32 bytes for everyone."""
    prk = hmac.new(b"\0" * 32, repo.encode(), hashlib.sha256).digest()
    return hmac.new(prk, _KEY_INFO + b"\1", hashlib.sha256).digest()


def _target(public_key):
    return hashlib.sha1(public_key + SALT).hexdigest()  # BEP 44: where a salted mutable item is stored


def _encode(repo, entries):
    return json.dumps({"v": 1, "repo": repo, "t": entries}, separators=(",", ":"), ensure_ascii=False).encode()


def _entry(raw):
    """A stored entry with only the known fields, or None if it is malformed."""
    if not isinstance(raw, dict):
        return None
    e = {k: raw[k] for k in ("ih", "ih2", "n", "sz", "f", "at", "note") if k in raw}
    if not ("ih" in e or "ih2" in e):
        return None
    ok = (
        all(isinstance(e.get(k, ""), str) for k in ("ih", "ih2", "n", "note"))
        and all(type(e.get(k, 0)) is int and e.get(k, 0) >= 0 for k in ("sz", "f", "at"))
        and (not e.get("ih") or _HEX40.fullmatch(e["ih"]))
        and (not e.get("ih2") or _HEX64.fullmatch(e["ih2"]))
        and len(e.get("n", "")) <= 255
        and len(e.get("note", "")) <= _MAX_NOTE
    )
    return e if ok else None


def entries(item, repo):
    """The valid entries of a stored value for repo; a malformed value has none."""
    try:
        value = json.loads(item)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        return []
    if not (isinstance(value, dict) and value.get("v") == 1 and value.get("repo") == repo):
        return []
    found = value.get("t")
    return [e for e in map(_entry, found) if e] if isinstance(found, list) else []


def _same(a, b):
    return any(a.get(k) and a.get(k) == b.get(k) for k in ("ih", "ih2"))


def merge(item, repo, entry):
    """The value to put: entry first, then the newest other entries that still fit in 1000 bytes, 4 at most."""
    others = sorted((e for e in entries(item, repo) if not _same(e, entry)), key=lambda e: -e.get("at", 0))
    kept = []
    for e in [entry, *others]:
        if len(kept) < _MAX_ENTRIES and len(lt.bencode(_encode(repo, [*kept, e]))) <= _MAX_VALUE:
            kept.append(e)
    if not kept:
        raise ValueError("this torrent's entry alone is over the 1000 bytes a DHT item can hold")
    return _encode(repo, kept)


def _from_torrent_info(ti):
    hashes, fs = ti.info_hashes(), ti.files()
    real = real_files(fs)
    return {
        "ih": str(hashes.v1) if hashes.has_v1() else None,
        "ih2": str(hashes.v2) if hashes.has_v2() else None,
        "n": ti.name(),
        "sz": sum(fs.file_size(i) for i in real),
        "f": len(real),
    }


def describe(target):
    """The entry for a .torrent file, magnet or infohash. A magnet's file list comes over the DHT when a peer
    sends it in time; otherwise the entry is the infohash and the magnet's name."""
    if target.lower().endswith(".torrent") and Path(target).is_file():
        e = _from_torrent_info(lt.torrent_info(target))
    elif m := magnet.target_magnet(target):
        try:
            with magnet.with_metadata(m, tempfile.gettempdir()) as h:
                e = _from_torrent_info(h.torrent_file())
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
    return {k: v for k, v in e.items() if v is not None}


def magnet_of(e):
    params = []
    if e.get("ih"):
        params.append(f"xt=urn:btih:{e['ih']}")
    if e.get("ih2"):
        params.append(f"xt=urn:btmh:1220{e['ih2']}")
    if e.get("n"):
        params.append(f"dn={urllib.parse.quote(e['n'])}")
    return "magnet:?" + "&".join(params)


def _publish_round(session, repo, keys, entry):
    found = alerts.dht_get(session, keys[1], SALT, _PUBLISH_GET_TIMEOUT)
    value = merge(found[1] if found else b"", repo, entry)
    stored = alerts.dht_put(session, *keys, value, SALT, _PUT_TIMEOUT)
    if not stored or not stored[1]:
        print(f"{_target(keys[1])}  not stored: no DHT node answered", flush=True)
        return False
    print(f"{_target(keys[1])}  seq {stored[0]}  stored on {stored[1]} nodes", flush=True)
    return True


def publish(args):
    from pirateface.client.torrent_session import _get_session

    repo = normalize(args.repo)
    if args.note and len(args.note) > _MAX_NOTE:
        raise ValueError(f"--note is {len(args.note)} characters; {_MAX_NOTE} at most")
    session, keys = _get_session(), keypair(repo_seed(repo))
    entry = describe(args.target)
    if args.note:
        entry["note"] = args.note
    while True:
        stored = _publish_round(session, repo, keys, entry)
        if args.once:
            return 0 if stored else 1
        time.sleep(_REPUBLISH)


def resolve(args):
    from pirateface.client.torrent_session import _get_session

    repo = normalize(args.repo)
    public_key = keypair(repo_seed(repo))[1]
    found = alerts.dht_get(_get_session(), public_key, SALT, _RESOLVE_TIMEOUT)
    listed = entries(found[1], repo) if found else []
    if not listed:
        print(f"no pointer for {repo} on the DHT (looked for {_RESOLVE_TIMEOUT}s)", file=sys.stderr)
        return 1
    for e in listed:
        e["magnet"] = magnet_of(e)
    if args.json:
        print(json.dumps({"repo": repo, "seq": found[0], "warning": _WARNING, "t": listed}, indent=2))
        return 0
    from pirateface import ui

    print(f"{repo}: {_WARNING}")
    for e in listed:
        print()
        ui.aligned(
            [
                ("name", e.get("n")),
                ("size", f"{e['sz'] / 1e9:.2f} GB" if "sz" in e else None),
                ("files", e.get("f")),
                ("published", time.strftime("%Y-%m-%d %H:%M", time.localtime(e["at"])) if "at" in e else None),
                ("note", e.get("note")),
                ("magnet", e["magnet"]),
            ]
        )
    return 0


def register(subparsers):
    p = subparsers.add_parser(
        "keep",
        help="publish or find a model's magnet on the DHT by its repo id",
        description="A pointer from a repo id to a torrent, stored on the BitTorrent DHT (BEP 44) under a key "
        "anyone can derive from the id. It keeps a model findable after it leaves Hugging Face. Anyone can write "
        "it; your torrent client checks every piece against the infohash it names.",
    )
    sub = p.add_subparsers(dest="keep_cmd", required=True)
    pub = sub.add_parser(
        "publish",
        help="add a torrent to the repo id's pointer and keep it fresh",
        description="Adds the torrent to the pointer for --repo, keeping the entries others published (4 newest "
        "that fit). Without --once it republishes every 30 minutes until Ctrl-C, since DHT nodes drop items after "
        "about 2 hours. Nothing is added to qBittorrent and nothing is downloaded. Keep the files seeded "
        "(e.g. `pf seed <magnet> FOLDER`), or the pointer leads nowhere.",
    )
    pub.add_argument("target", help="a .torrent file, magnet:? URI or bare infohash (40-hex v1, 64-hex v2)")
    pub.add_argument("--repo", required=True, help="Hugging Face id, author/model")
    pub.add_argument("--note", help=f"a short public note, {_MAX_NOTE} characters at most")
    pub.add_argument("--once", action="store_true", help="publish once and exit")
    res = sub.add_parser(
        "resolve",
        help="print the magnets the DHT holds for a repo id",
        description=f"Prints each entry of the repo id's pointer and its magnet. This is a {_WARNING}.",
    )
    res.add_argument("repo", help="Hugging Face id, author/model")
    res.add_argument("--json", action="store_true", help="print JSON")
    return p


def run(args):
    try:
        return publish(args) if args.keep_cmd == "publish" else resolve(args)
    except (ValueError, RuntimeError) as e:  # bad repo id, note or target; a .torrent libtorrent refuses
        print(f"error: {e}", file=sys.stderr)
        return 1
