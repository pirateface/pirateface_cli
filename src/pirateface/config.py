import os


def flag(name):
    return os.environ.get(name, "") not in ("", "0")


API = os.environ.get("PF_API", "https://pirateface.co")
MAX_UPLOAD_BYTES = 3_000_000  # the largest .torrent the site takes in an upload
MIN_FILE_BYTES = 1 << 20  # 1 MiB: below this a file is neither worth a per-file swarm nor identifiable by sha256
TORRENT_OVERSIZE_MESSAGE = "the .torrent is over the 3 MB upload limit"  # the one message for that
CACHE_DIR = os.environ.get("PF_CACHE") or os.path.expanduser("~/.cache/pirateface")  # noqa: PTH111  # pathlib slows every Python startup
SEEDS = os.environ.get("PIRATEFACE_SEEDS") or os.path.expanduser("~/pirateface-seeds")  # noqa: PTH111  # links and .torrent files
# No inbound: bind localhost only; explicit PF_LISTEN still wins.
SWARM_NO_INCOMING = flag("PF_NO_INCOMING")
_LISTEN_OVERRIDE = os.environ.get("PF_LISTEN")
LISTEN = _LISTEN_OVERRIDE or ("127.0.0.1:0,[::1]:0" if SWARM_NO_INCOMING else "0.0.0.0:0,[::]:0")
METADATA_TIMEOUT = float(os.environ.get("PF_METADATA_TIMEOUT", "30"))
STALL_TIMEOUT = float(os.environ.get("PF_STALL_TIMEOUT", "60"))
PF_ONLY_STALL_TIMEOUT = float(os.environ.get("PF_ONLY_STALL_TIMEOUT", "600"))


_ENV_RATE = os.environ.get("PF_MAX_UPLOAD_RATE")
SWARM_UPLOAD_RATE = 0
SWARM_UPLOAD_RATE_ERROR = None
if _ENV_RATE is not None:
    # Decimal MB/s as libtorrent's bytes per second, refusing what libtorrent would silently clamp to unlimited.
    try:
        _rate_bytes = int(float(_ENV_RATE) * 1_000_000)
    except (ValueError, OverflowError):
        _rate_bytes = 0
    if 1 <= _rate_bytes <= 2**31 - 1:
        SWARM_UPLOAD_RATE = _rate_bytes
    else:
        SWARM_UPLOAD_RATE_ERROR = (
            "PF_MAX_UPLOAD_RATE: use a rate between 1 byte/s and 2147 MB/s "
            f"(decimal MB/s, e.g. 5 for 5 MB/s; got {_ENV_RATE!r})"
        )


# The swarm's rate caps in bytes per second; 0 is unlimited. `pf download --max-upload-rate / --max-download-rate`
# set them, and `--no-upload` sets SWARM_NO_UPLOAD, before the libtorrent session exists. The environment provides
# the same defaults for hook-mode sessions, where no CLI flags are parsed; explicit CLI flags override them.
SWARM_DOWNLOAD_RATE = 0
# Share nothing meaningful while downloading (libtorrent has no true zero: the session uploads at a byte a second).
SWARM_NO_UPLOAD = flag("PF_NO_UPLOAD")
# No DHT: peers come from the torrent's trackers and web seeds only.
SWARM_NO_DHT = flag("PF_NO_DHT")
if SWARM_NO_UPLOAD and SWARM_UPLOAD_RATE and not SWARM_UPLOAD_RATE_ERROR:
    SWARM_UPLOAD_RATE_ERROR = "PF_NO_UPLOAD can't be combined with PF_MAX_UPLOAD_RATE"
