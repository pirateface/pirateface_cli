"""Local health and configuration summary for `pf status`."""

import json
import urllib.error
import urllib.request
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from pirateface import config
from pirateface._internal.http import user_agent
from pirateface._internal.key import read_key
from pirateface.index import mirror


def register(sub):
    p = sub.add_parser(
        "status",
        help="show local hook settings, site reachability, cache usage and index state",
        description="Print a compact summary of Pirate Face's local configuration, site reachability, "
        "cache disk usage, offline index build, and Smart Seeding state.",
    )
    p.add_argument("--json", action="store_true", help="output machine-readable JSON")


def _site_reachable(url, timeout=2.0):
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": user_agent()})
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True  # server responded
    except (OSError, ValueError):
        return False


def _dir_bytes(path):
    if not path.is_dir():
        return 0
    total = 0
    for item in path.rglob("*"):
        try:
            if item.is_file() and not item.is_symlink():
                total += item.stat().st_size
        except OSError:
            pass
    return total


def _fleet_summary(fleet_dir):
    manifest = fleet_dir / "state.json"
    if not manifest.is_file():
        return {"held_files": 0, "held_bytes": 0}
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return {"held_files": 0, "held_bytes": 0}
        return {
            "held_files": len(entries),
            "held_bytes": sum(int(e.get("size_bytes", 0)) for e in entries if isinstance(e, dict)),
        }
    except (OSError, ValueError, TypeError):
        return {"held_files": 0, "held_bytes": 0}


def _fmt_bytes(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def collect():
    try:
        ver = version("pirateface")
    except PackageNotFoundError:
        ver = "unknown"
    cache_dir = Path(config.CACHE_DIR)
    idx_state = mirror.state()
    idx_build = idx_state.get("build") if isinstance(idx_state, dict) else None
    buckets = {name: _dir_bytes(cache_dir / name) for name in ("downloads", "torrents", "index", "fleet")}
    return {
        "version": ver,
        "hook": {
            "enabled": not config.flag("PF_DISABLE"),
            "hf_first": config.flag("PF_HF_FIRST"),
        },
        "swarm": {
            "listen": config.LISTEN,
            "dht": not config.SWARM_NO_DHT,
            "no_upload": config.SWARM_NO_UPLOAD,
            "max_upload_rate_bps": config.SWARM_UPLOAD_RATE,
        },
        "site": {
            "url": config.API,
            "reachable": _site_reachable(config.API),
            "key_configured": bool(read_key()),
        },
        "cache": {
            "dir": str(cache_dir),
            "buckets_bytes": buckets,
            "total_bytes": sum(buckets.values()),
        },
        "index": {"build": idx_build},
        "fleet": _fleet_summary(cache_dir / "fleet"),
    }


def run(args):
    info = collect()
    if args.json:
        print(json.dumps(info, indent=2))
        return
    hook = (
        "disabled (PF_DISABLE=1)"
        if not info["hook"]["enabled"]
        else ("active (HF first)" if info["hook"]["hf_first"] else "active (swarm first)")
    )
    upload = (
        "disabled"
        if info["swarm"]["no_upload"]
        else (
            f"{info['swarm']['max_upload_rate_bps'] / 1_000_000:.2g} MB/s"
            if info["swarm"]["max_upload_rate_bps"]
            else "unlimited"
        )
    )
    site_status = "reachable" if info["site"]["reachable"] else "unreachable"
    key_status = "configured" if info["site"]["key_configured"] else "not set"
    idx_build = info["index"]["build"] or "not synced"
    print(f"pirateface {info['version']}")
    print(f"  hook:    {hook}")
    print(
        f"  swarm:   listen {info['swarm']['listen']} | dht {'on' if info['swarm']['dht'] else 'off'} | upload {upload}"
    )
    print(f"  site:    {info['site']['url']} ({site_status}) | key {key_status}")
    print(f"  index:   {idx_build}")
    print(f"  cache:   {info['cache']['dir']} ({_fmt_bytes(info['cache']['total_bytes'])})")
    if info["fleet"]["held_files"]:
        print(f"  fleet:   {info['fleet']['held_files']} files ({_fmt_bytes(info['fleet']['held_bytes'])})")
