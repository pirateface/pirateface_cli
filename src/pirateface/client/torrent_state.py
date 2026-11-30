"""Module-level state for the torrent download path: cache dir, locks and per-repo maps.

Shared by the lifecycle, metainfo, stats and helper modules. Split from torrent.py.
"""

import enum
import threading
from pathlib import Path

from pirateface import config

CACHE_DIR = Path(config.CACHE_DIR)
_lock = threading.Lock()
_handles = {}  # repo_id -> its state once asked: a torrent handle, RepoState.NO_SWARM, or the Unsafe that refused it
_wanted = {}
_active = {}  # repo_id -> fetch_file calls currently downloading
_setup = {}  # repo_id -> lock serialising handle setup
_idle_cv = threading.Condition(_lock)  # signalled when a repo's in-flight fetch count drops


class RepoState(enum.Enum):
    """A repo's _handles state other than its torrent handle: no usable swarm answer."""

    NO_SWARM = "not listed, no usable answer, or no file list in time: Hugging Face serves it"


def _setup_lock(repo_id):
    """Serialises handle creation/re-add per repo so parallel fetches share one handle."""
    with _lock:
        return _setup.setdefault(repo_id, threading.Lock())


def _remember(repo_id, state):
    """One map says what happened to a repo, so nothing has to be kept in step with it."""
    with _lock:
        _handles[repo_id] = state
