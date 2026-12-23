"""The paths pf leaves out of a .torrent: hidden paths, __pycache__ trees, SSH keys, certificate and
credential files, and partial-download artifacts.

The regex is the single source of truth for what a torrent may list: package.py stages with it, and the work lane
excludes the same paths before hashing. Pure path logic; nothing else."""

import re

SKIP = re.compile(
    r"(^|/)(\.|__pycache__/|id_(rsa|dsa|ecdsa|ed25519)(?:[-_]sk)?)|\.(pem|key|ppk|p12|pfx|kdbx|incomplete|lock|part)$",
    re.IGNORECASE,
)


def is_skipped_path(rel):
    """True when rel (a POSIX path relative to the folder root) is left out of the torrent: hidden paths,
    __pycache__ trees, SSH keys, certificate and credential files, and partial-download artifacts."""
    return bool(SKIP.search(rel))


def is_skipped_dir(rel):
    """True when a directory rel is left out of the torrent: its whole tree goes with it."""
    return bool(SKIP.search(rel + "/"))


def kept_files(files):
    """files: dicts with a "path" key in POSIX relative form. The ones is_skipped_path() keeps, in their own order."""
    return [f for f in files if not is_skipped_path(f["path"])]
