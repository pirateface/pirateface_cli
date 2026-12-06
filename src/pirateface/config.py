import os


def flag(name):
    return os.environ.get(name, "") not in ("", "0")


API = os.environ.get("PF_API", "https://pirateface.co")
MAX_UPLOAD_BYTES = 3_000_000  # the largest .torrent the site takes in an upload
MIN_FILE_BYTES = 1 << 20  # 1 MiB: below this a file is neither worth a per-file swarm nor identifiable by sha256
TORRENT_OVERSIZE_MESSAGE = "the .torrent is over the 3 MB upload limit"  # the one message for that
CACHE_DIR = os.environ.get("PF_CACHE") or os.path.expanduser("~/.cache/pirateface")  # noqa: PTH111  # pathlib slows every Python startup
SEEDS = os.environ.get("PIRATEFACE_SEEDS") or os.path.expanduser("~/pirateface-seeds")  # noqa: PTH111  # links and .torrent files
LISTEN = os.environ.get("PF_LISTEN", "0.0.0.0:0,[::]:0")
METADATA_TIMEOUT = float(os.environ.get("PF_METADATA_TIMEOUT", "30"))
STALL_TIMEOUT = float(os.environ.get("PF_STALL_TIMEOUT", "60"))
PF_ONLY_STALL_TIMEOUT = float(os.environ.get("PF_ONLY_STALL_TIMEOUT", "600"))
# The swarm's rate caps in bytes per second; 0 is unlimited. `pf download --max-upload-rate / --max-download-rate`
# set them, and `--no-upload` sets SWARM_NO_UPLOAD, before the libtorrent session exists.
SWARM_UPLOAD_RATE = 0
SWARM_DOWNLOAD_RATE = 0
# Share nothing meaningful while downloading (libtorrent has no true zero: the session uploads at a byte a second).
SWARM_NO_UPLOAD = False
# No DHT: peers come from the torrent's trackers and web seeds only.
SWARM_NO_DHT = False
