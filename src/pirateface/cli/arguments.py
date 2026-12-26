import argparse
import math
import os
import re

_WORK_NAME = re.compile(r"[A-Za-z0-9._-]{1,24}")
_AUTHOR = re.compile(r"\w[\w.-]{0,95}", re.ASCII)
_MAX_AUTHORS = 100  # the most the plan endpoint accepts


def _nonempty(value):
    """Distinguish an empty shell expansion from an omitted target or the current directory."""
    if not value:
        raise argparse.ArgumentTypeError("the target must not be empty")
    return value


def _work_name(value):
    if not _WORK_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("use 1 to 24 letters, digits, dots, underscores or hyphens")
    return value


def _validate(value, cast, ok, message):
    """argparse `type` for a number: a value that is unparsable or outside `ok` is rejected with one message."""
    try:
        parsed = cast(value)
    except ValueError:
        raise argparse.ArgumentTypeError(message) from None
    if not ok(parsed):
        raise argparse.ArgumentTypeError(message)
    return parsed


def _max_size(value):
    return _validate(value, int, lambda n: n >= 0, "use a whole number of GiB (0 = no limit)")


def _dual_seed_limit(value):
    return _validate(value, int, lambda n: n >= 0, "use a whole number of torrents (0 or more)")


def _max_ram_gb(value):
    return _validate(
        value,
        float,
        lambda n: n >= 0 and math.isfinite(n),
        "use a non-negative number of GiB (0 = disable RAM budget)",
    )


def _download_rate(value):
    return _validate(value, float, lambda n: n > 0 and math.isfinite(n), "use a positive number of MB/s")


def _account_copies(value):
    return _validate(value, int, lambda n: 1 <= n <= 8, "use a whole number from 1 to 8")


def _file_size_gb(value):
    """MIN:MAX in decimal GB, as [min, max]."""
    return _validate(
        value,
        lambda text: [float(size) for size in text.split(":")],
        lambda sizes: len(sizes) == 2 and all(map(math.isfinite, sizes)) and 0 <= sizes[0] <= sizes[1],
        "use MIN:MAX in GB, for example 1:50 or 0.5:20",
    )


class _Authors(argparse.Action):
    """Collects the names of every use of a repeatable option, commas split, each name once."""

    def __call__(self, _parser, namespace, values, *_):
        names = [name.strip() for name in values.split(",")]
        for name in names:
            if not _AUTHOR.fullmatch(name):
                raise argparse.ArgumentError(self, f"not a Hugging Face author name: {name!r}")
        authors = list(dict.fromkeys([*(getattr(namespace, self.dest) or []), *names]))
        if len(authors) > _MAX_AUTHORS:
            raise argparse.ArgumentError(self, f"use at most {_MAX_AUTHORS} authors")
        setattr(namespace, self.dest, authors)


def _connections(value):
    from pirateface.work.source import MAX_CONNECTIONS

    return _validate(value, int, lambda n: 1 <= n <= MAX_CONNECTIONS, f"use a whole number from 1 to {MAX_CONNECTIONS}")


def _swarm_rate(value):
    """Decimal MB/s as libtorrent's bytes per second, refusing what libtorrent would silently clamp to unlimited."""
    try:
        bytes_per_second = int(float(value) * 1_000_000)
    except (ValueError, OverflowError):
        bytes_per_second = 0
    if not 1 <= bytes_per_second <= 2**31 - 1:
        raise argparse.ArgumentTypeError("use a rate between 1 byte/s and 2147 MB/s")
    return bytes_per_second


def _fleet_budget(value, minimum=1):
    """--budget as a byte count: a human binary size (200G, 1.5T) or a bare whole number of bytes."""
    from pirateface.fleet.size import parse_budget

    try:
        return parse_budget(value, minimum)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _budget_or_zero(value):
    return _fleet_budget(value, 0)


def _hashing_threads(value):
    """Reject an invalid thread count before starting work or acquiring a lease."""
    from pirateface.seed.submit.helpers import MAX_HASHING_THREADS

    try:
        threads = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number") from None
    if not 1 <= threads <= MAX_HASHING_THREADS:
        raise argparse.ArgumentTypeError(f"must be from 1 to {MAX_HASHING_THREADS}")
    return threads


def _file_path(value):
    from pirateface.listing import unsafe_path

    if why := unsafe_path(value, windows=os.name == "nt"):
        raise argparse.ArgumentTypeError(why)
    return value
