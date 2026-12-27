"""Swap huggingface_hub's file download for a torrent download, checked against Hugging Face's fingerprint."""

import contextlib
import functools
import hashlib
import inspect
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

from pirateface import config, ui
from pirateface._internal import http
from pirateface._internal.regex import DIGEST
from pirateface.client import api, torrent
from pirateface.huggingface import transport
from pirateface.index import mirror

FUNC = "_download_to_tmp_and_move"
# FUNC isn't passed the repo id, so the outer functions record it here.
OUTER = ("_hf_hub_download_to_cache_dir", "_hf_hub_download_to_local_dir")


def log(msg):
    print(f"[pirateface] {msg}", file=sys.stderr, flush=True)


def install(file_download):
    original = getattr(file_download, FUNC, None)
    if original is None:
        log(f"huggingface_hub has no {FUNC}; torrent downloads disabled")
        return

    signature = inspect.signature(original)

    @functools.wraps(original)
    def patched(*args, **kwargs):
        try:
            bound = signature.bind(*args, **kwargs).arguments
            dest = Path(bound["destination_path"])
            cached = dest.exists() and not bound.get("force_download")
            name = bound["filename"]
            etag = bound["etag"]
        except Exception:
            # A huggingface_hub update renamed or dropped these arguments: let the original call raise,
            # never let the hook itself break the download.
            return original(*args, **kwargs)
        download = transport.DOWNLOAD.get()
        if cached or download is None:
            return original(*args, **kwargs)
        if transport.authenticated(bound.get("headers")):
            download.authenticated = True
        if config.flag("PF_HF_FIRST"):
            try:
                return original(*args, **kwargs)
            except Exception as e:
                if _auth_failure(e):
                    raise
                with contextlib.suppress(Exception):
                    if _from_torrent(name, etag, dest):
                        return None
                raise
        try:
            if _from_torrent(name, etag, dest):
                return None
        except torrent.Unavailable as e:
            ui.from_hf(name, str(e) or None)
        except Exception as e:
            ui.from_hf(name, str(e) or type(e).__name__)
        return original(*args, **kwargs)

    setattr(file_download, FUNC, patched)
    transport.install()
    _hide_token_nag()
    for name in OUTER:
        setattr(file_download, name, _remember_repo(getattr(file_download, name)))


def _hide_token_nag():
    """Silence the "set a HF_TOKEN" server warning only; other server warnings still show."""
    try:
        from huggingface_hub.utils import _http

        _http._WARNED_TOPICS.add("unauthenticated")
    except (ImportError, AttributeError):
        pass


def _auth_failure(error):
    """Don't treat a refused credential as a missing model (which a tokenless 401 can mean)."""
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(error, "status_code", None)
    if status not in (401, 403):
        return False
    if (download := transport.DOWNLOAD.get()) and download.authenticated is not False:
        return True
    try:
        request = getattr(response, "request", None)
    except RuntimeError:  # httpx2 response without a request
        return False
    return transport.authenticated(getattr(request, "headers", None))


def _remember_repo(outer):
    from huggingface_hub import constants

    @functools.wraps(outer)
    def wrapper(*args, **kwargs):
        repo_id = kwargs.get("repo_id")
        if (
            kwargs.get("repo_type") not in (None, "model")
            or kwargs.get("local_files_only")
            or constants.HF_HUB_OFFLINE
            or (kwargs.get("endpoint") or constants.ENDPOINT).rstrip("/") != transport.HUB
        ):
            repo_id = None
        # The Hub removes Authorization from these headers in place before following a CDN redirect.
        # No header here does not prove anonymity: the client can add credentials later.
        authenticated = True if kwargs.get("token") or transport.authenticated(kwargs.get("headers")) else None
        token = transport.DOWNLOAD.set(transport.Download(repo_id, authenticated) if repo_id else None)
        try:
            return outer(*args, **kwargs)
        finally:
            transport.DOWNLOAD.reset(token)

    return wrapper


# repo_id -> (expires_at, is_public). Thread-safe because downloads can run in parallel.
_PUBLIC_CACHE = {}
_PUBLIC_CACHE_LOCK = threading.Lock()
_PUBLIC_TTL = {True: 300, False: 60}


def _public(repo_id):
    """Confirm a possibly signed-in download is public before sending its name to the site, even for rescue.
    Ask the Hub anonymously, outside our own transport: a Pirate Face answer is not evidence."""
    now = time.monotonic()
    with _PUBLIC_CACHE_LOCK:
        cached = _PUBLIC_CACHE.get(repo_id)
        if cached is not None and cached[0] > now:
            return cached[1]
    try:
        status, model = http.request_json(
            f"{transport.HUB}/api/models/{repo_id}?expand=private&expand=gated", 5, policy=http.NO_REDIRECTS
        )
        public = (
            status == 200
            and isinstance(model, dict)
            and model.get("id") == repo_id
            and model.get("private") is False
            and model.get("gated") is False
        )
    except Exception:
        public = False
    with _PUBLIC_CACHE_LOCK:
        _PUBLIC_CACHE[repo_id] = (time.monotonic() + _PUBLIC_TTL[public], public)
    return public


def _accept_terms():
    """The terms id the download CLI placed in the environment, or None."""
    return os.environ.get("PF_ACCEPT_TERMS") or None


def _from_torrent(filename, etag, dest):
    download = transport.DOWNLOAD.get()
    if download is None:
        return False
    if config.SWARM_UPLOAD_RATE_ERROR:
        # Hook mode runs inside another Python program: never let a mistyped PF_MAX_UPLOAD_RATE raise SystemExit.
        raise torrent.Unavailable(config.SWARM_UPLOAD_RATE_ERROR)
    repo_id = download.repo_id
    if (
        download.authenticated is not False
        and repo_id.split("/")[0].lower() != transport.PF_NAMESPACE
        and not _public(repo_id)
    ):
        return False
    if config.flag("PF_HF_FIRST"):
        log(f"{ui.printable(filename)}: Hugging Face failed; trying the swarm")
    # Set when Pirate Face answered for Hugging Face: the etag is then the listing's sha256 (or the cached
    # index's stand-in), and there is no Hugging Face to finish the file if the swarm stalls.
    answered = transport.ANSWERED.get((repo_id, filename))
    try:
        pf_only = api.pf_only(repo_id) is not None or answered is not None
    except (api.Unreadable, api.Unreachable) as e:
        # The site is down, or answered and we could not read it: the cached index may still name this
        # repo's swarm, so try it before handing the file to Hugging Face.
        if isinstance(e, api.Unreadable):
            transport.report_unreadable(repo_id, "trying the cached index")
        return _from_index(repo_id, filename, dest, etag, answered)
    src = torrent.fetch_file(
        repo_id,
        filename,
        config.PF_ONLY_STALL_TIMEOUT if pf_only else config.STALL_TIMEOUT,
        accept_terms=_accept_terms(),
    )
    if not _place_checked(src, dest, etag):
        raise ValueError("torrent copy didn't match Hugging Face's fingerprint")
    ui.from_swarm(filename, src.stat().st_size, "Pirate Face" if pf_only else "Hugging Face")
    return True


def _etag_hex(etag):
    """An HF etag as the digest it names: no weak-validator prefix, no quotes."""
    return (etag or "").removeprefix("W/").strip('"')


def _from_index(repo_id, filename, dest, etag, answered=None):
    """Fetch the file from the swarm the cached index names, when Pirate Face cannot be reached.

    The check is the Hugging Face fingerprint the download already holds: it is what ties these bytes to a
    repo and a revision. Without one there is nothing to compare, so the file is left to Hugging Face.

    `answered`: the cached index's own listing stood in for Hugging Face, so there is no fingerprint, only a
    cache key. The check is then Hugging Face's fingerprint when Hugging Face answers, and the torrent's own
    piece hashes (which the index's infohash commits to) when it does not.
    """
    entry = _index_entry(repo_id)
    torrent_checked = answered is not None and answered["files"][filename][1] is None
    if torrent_checked:
        fingerprint = _hub_fingerprint(repo_id, entry.commit, filename)
        if fingerprint is not None:
            etag, torrent_checked = fingerprint, False
    # Checked before the download, and on the shape _place_checked can compare -- it compares against
    # hexdigest(), which is lowercase, so normalise here rather than fetching a file that cannot match.
    etag = _etag_hex(etag).lower()
    if not torrent_checked and not DIGEST.fullmatch(etag):
        raise torrent.Unavailable("Hugging Face gave no fingerprint to check the index's copy against")
    # Hugging Face can take the file if the swarm stalls, unless the index stood in for it.
    stall = config.PF_ONLY_STALL_TIMEOUT if answered else config.STALL_TIMEOUT
    src = _fetch_indexed(repo_id, filename, entry, stall)
    if not _place_checked(src, dest, etag, torrent_checked):
        raise torrent.Unavailable("the cached index's copy is not the revision Hugging Face named")
    checked_by = "the torrent's own hashes" if torrent_checked else "Hugging Face"
    ui.from_index(filename, src.stat().st_size, entry.build, checked_by)
    return True


def _index_entry(repo_id):
    """The cached index's entry for the repo; Unavailable says why there is none."""
    entry = mirror.resolve(repo_id)
    if entry is None:
        raise torrent.Unavailable(
            "the cached index lost a removals list, so it is not being used"
            if mirror.broken()
            else "not in the cached index"
        )
    return entry


def _hub_fingerprint(repo_id, commit, filename):
    """Hugging Face's own fingerprint for a file the index has none for, or None when it cannot answer.

    When it answers, the bytes are held to that, not to nothing. Only when it cannot is the torrent's own
    hashes the check. An answer that lacks the file is an answer: don't fall through to the torrent's own
    hashes when Hugging Face is reachable and has nothing to give."""
    try:
        from pirateface.seed import hub

        files = hub.model(repo_id, commit)[2]
    except Exception as e:
        log(
            f"{filename}: Hugging Face could not answer with a fingerprint ({e}); the torrent's own hashes are the check"
        )
        return None
    pair = files.get(filename)
    if not (pair and pair[0]):
        raise torrent.Unavailable(f"Hugging Face answered but has no fingerprint for {filename}")
    return _etag_hex(pair[0]).lower()


def _fetch_indexed(repo_id, filename, entry, stall):
    """Download the file from the swarm the index entry names."""
    try:
        return torrent.fetch_file(repo_id, filename, stall, magnet=entry.magnet, accept_terms=_accept_terms())
    except torrent.NotInTorrent:
        # The repo is in the index but its torrent carries only part of it: say so, before Hugging Face
        # ends up filling the rest.
        raise torrent.Unavailable(
            f"the cached index's copy of {repo_id} (build {entry.build}) does not have this file"
        ) from None


def _place_checked(src, dest, etag, torrent_checked=False):
    """Copy src to dest, hashing it on the way, and move it into place only if the fingerprint matches
    (sha256 for LFS files, git blob sha1 otherwise). One read instead of one to check and one to copy;
    copy, never a hard link: HF blobs are read-only, which would lock libtorrent out of a shared inode.

    torrent_checked: no fingerprint (the cached index stood in for Hugging Face), so libtorrent counting
    a piece only once its hash matches is the check; the bytes are copied as they are."""
    etag = _etag_hex(etag)
    if torrent_checked:
        h = None
    elif len(etag) == 64:
        h = hashlib.sha256()
    elif len(etag) == 40:
        h = hashlib.sha1(b"blob %d\0" % src.stat().st_size)
    else:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=f"{dest.name}.pf.incomplete.", delete=False) as tf:
        tmp = Path(tf.name)
    try:
        with src.open("rb") as f, tmp.open("wb") as out:
            while chunk := f.read(1 << 20):
                if h is not None:
                    h.update(chunk)
                out.write(chunk)
        if h is not None and h.hexdigest() != etag:
            return False
        tmp.chmod(0o644)  # the temp file is created owner-only; the cache must be readable by other users
        tmp.replace(dest)
        return True
    finally:
        tmp.unlink(missing_ok=True)
