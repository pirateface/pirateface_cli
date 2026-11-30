"""Shared constants and helpers for pf seed --upgrade."""

import time

from pirateface.seed.per_file.command import NEEDS_QBITTORRENT, qbittorrent
from pirateface.seed.user import SeedError

# The nudge is a note, not a wait: a slow or down client or site must never hold up `pf seed`.
# Two bounds keep it fast, and together they cover every call the nudge makes:
#   NUDGE_CALL_TIMEOUT — one HTTP request may not take longer than this;
#   NUDGE_TOTAL_BUDGET — the whole scan, every torrent, may not take longer than this either.
# The budget is checked before each call; the per-call timeout is the smaller of the cap and the
# remaining budget, so no call can outlive the total budget. A spent budget stops the scan with the
# pairs found so far.
NUDGE_CALL_TIMEOUT = 5.0
NUDGE_TOTAL_BUDGET = 10.0


class _ScanBudget:
    """One nudge scan's wall-clock budget."""

    def __init__(self, seconds):
        self._deadline = time.monotonic() + seconds

    def call_timeout(self, per_call):
        """Timeout for one call: the per-call cap, or the left-over budget if smaller."""
        return max(0.0, min(per_call, self._deadline - time.monotonic()))

    def expired(self):
        return self._deadline - time.monotonic() <= 0


def _qbittorrent():
    qbt = qbittorrent()
    if not qbt:
        raise SeedError(NEEDS_QBITTORRENT)
    return qbt


# How many problems --upgrade --mine prints in full before collapsing the rest.
MAX_PROBLEMS = 20
