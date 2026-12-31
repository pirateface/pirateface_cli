"""One way to write a file atomically: a temp file in the same folder, then a rename."""

import os
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

REPLACE_SECONDS = 2


def retry_on_permission_error(call, seconds, interval):
    """Return call()'s result, retrying while Windows refuses with PermissionError for up to seconds."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return call()
        except PermissionError:
            if time.monotonic() > deadline:
                raise
        time.sleep(interval)


def _replace(tmp, dest):
    """Rename tmp to dest. Windows refuses that while another program has one of them open, as a virus scanner or
    `pf status` does for a moment: try again for up to REPLACE_SECONDS."""
    return retry_on_permission_error(lambda: tmp.replace(dest), REPLACE_SECONDS, 0.05)


@contextmanager
def _temp_dest(dest):
    """Yield the temp file path for dest (same folder, unique per write); replace it with dest on success.

    Any failure before the rename removes the temp file, so a crash or a full disk leaves no half-written
    file behind.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{uuid.uuid4().hex}.part")
    try:
        yield tmp
        _replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_bytes(path, data, mode=None):
    """Write bytes to path atomically, so a crash or a full disk leaves no half-written file behind.

    mode: the temp file's permission bits (e.g. 0o600 for a file readable by this user only); None keeps the
    default umask.
    """
    if mode is None:
        with _temp_dest(path) as tmp:
            tmp.write_bytes(data)
    else:
        write_chunks(path, (data,), mode=mode)


def write_chunks(path, chunks, *, mode):
    """Write byte chunks to one private temp file, then replace path after the file closes."""
    with _temp_dest(path) as tmp:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(tmp, flags, mode)
        try:
            with os.fdopen(fd, "wb") as f:
                fd = None
                if hasattr(os, "fchmod"):
                    os.fchmod(f.fileno(), mode)
                for chunk in chunks:
                    f.write(chunk)
        finally:
            if fd is not None:
                os.close(fd)


def copy_file(src, dest):
    """Copy a file into place atomically: a temp file in dest's folder, then a rename.

    The temp name is unique per call, so concurrent copies cannot share one; a failure removes the temp file,
    so a crash or a full disk leaves no half-written file behind.
    """
    with _temp_dest(dest) as tmp:
        shutil.copyfile(src, tmp)
