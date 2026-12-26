"""Pure helpers for the work runner: values in, values out (or a raised error). No printing."""

from pirateface import ui
from pirateface.work.errors import Oversize


def _job_size(job, max_bytes):
    # A size the site sent that is not a whole number (a string, a bool, a float with NaN or inf)
    # cannot be totalled or compared safely either, and state.py's saved-lease check accepts ints
    # only: the same refusal as no size at all, so a fresh lease and a resumed one cannot disagree.
    sizes = [f.get("size") for f in job["files"]]
    if any(s is None or not isinstance(s, int) or isinstance(s, bool) or s < 0 for s in sizes):
        # Refused with or without a cap: a lease that does not say how big it is cannot be checked against one,
        # and it cannot even be totalled for the line printed below.
        raise Oversize(f"{job['repoId']}: the lease does not say how big its files are")
    total = sum(sizes)
    if max_bytes and total > max_bytes:
        # The site can lease a job past the cap it was asked for (4,970 GB for a 20 GiB cap, seen live), so the
        # client refuses it rather than streaming gigabytes nobody asked for. The lease is kept to lapse on its
        # own: given back, the same row would be offered again at once. This costs the wait, not the data.
        raise Oversize(
            f"{job['repoId']} is {ui.gb(total)}, over the {max_bytes / 1024**3:.0f} GiB cap this run "
            f"asked for: not downloaded. Raise --max-size, or leave it off, to take jobs this size"
        )
    return total


def _said(answer, default):
    """The site's error text, or default. An answer body is JSON the site chose, so it is not guaranteed to be
    an object: a string, a list or a number is a body this client can report but cannot read fields from."""
    return answer.get("error", default) if isinstance(answer, dict) else default
