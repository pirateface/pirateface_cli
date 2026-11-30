"""pf work: the loop. Takes a job, builds it, submits it; --once takes one job and exits."""

import contextlib
import sys
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any

from pirateface import ui
from pirateface.client import api
from pirateface.config import API, flag
from pirateface.seed import hybrid, proofs, user
from pirateface.work import build, checkpoint, site, state
from pirateface.work.errors import LeaseHeld, LeaseLost, Oversize, WorkError, WorkUnreachable

WORK_BACKOFF_MIN = 30  # the first pause after a failed lease poll or a failed job; doubles to the cap
WORK_BACKOFF_MAX = 300  # cap for a failed poll or job; a lease the account still holds waits longer (LeaseHeld)
# The site drops a lease after 10 minutes without a renewal, which is the number its own recovery message states.
# Waiting past that, in one go, is the only pause a client can guarantee clears a lease it cannot release; see
# LeaseHeld for why it cannot release it. Against another worker it buys nothing but a polite retry cadence.
LEASE_HELD_PAUSE = 660


@dataclass(frozen=True)
class Backoff:
    """The pause both failure arms share. A site answer resets it; a failure doubles it up to the cap."""

    seconds: int = WORK_BACKOFF_MIN

    def reset(self) -> "Backoff":
        return Backoff(WORK_BACKOFF_MIN)

    def escalate(self) -> "Backoff":
        return Backoff(min(self.seconds * 2, WORK_BACKOFF_MAX))


@dataclass(frozen=True)
class LoopState:
    """Everything the loop carries between iterations."""

    pending: dict[str, Any] | None = None  # saved checkpoint to resume, or None to ask for a new job
    backoff: Backoff = field(default_factory=Backoff)


class NextAction(Enum):
    """What the loop does after a poll."""

    RETRY = auto()  # go back to the top of the loop
    EXIT = auto()  # return the exit code carried by the outcome


@dataclass(frozen=True)
class Outcome:
    """Typed verdict of one iteration of the loop; fields are only meaningful for the action shown."""

    action: NextAction
    state: LoopState
    message: str | None = None  # line to print before acting
    exit_code: int | None = None  # exit code when action is EXIT
    sleep: float | None = None  # seconds to sleep before acting
    stderr: bool = False  # True prints the message to stderr


def _release(key, job):
    """Give the lease back, best effort: unanswered, the lease lapses on its own. Never masks the
    outcome the caller is already deciding."""
    site.release(key, job["leaseId"])


def _consent():
    print(f"""
==> pf work: you build the torrent for one queued model at a time. Its files are streamed from
    Hugging Face through memory; no model bytes are written to disk. Their hashes and progress are saved
    in a private checkpoint so an interrupted run can resume. If resumable hashing is unavailable, progress
    is saved at file boundaries instead of piece boundaries. Checkpoints have no size limit.
    Block proofs may also use a temporary file. The torrent is listed on Pirate Face under your
    account. Verified work earns points: see {API}/how-it-works.
    Terms: {API}/terms#model-torrent-submissions""")
    if not user.YES and user.ask("    Type yes to start: ") != "yes":
        raise user.SeedError("not started")


def _job_size(job, max_bytes):
    sizes = [f.get("size") for f in job["files"]]
    if None in sizes:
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


def _process_job(job, key, trackers, name, max_bytes=None, max_download_rate=None):
    total = _job_size(job, max_bytes)
    ui.aligned(
        [
            ("revision", job["revision"][:12]),
            ("files", str(len(job["files"]))),
            ("size", ui.gb(total)),
            ("leased", job["repoId"]),
        ]
    )
    try:
        state.save(job, name)
        plen = hybrid.piece_length(total)
        saved = checkpoint.load_progress(job, plen, not flag("PF_NO_BLOCK_PROOFS"), name)

        def _attempt(saved_checkpoint):
            with proofs.sidecar(checkpoint.blocks_path(name)) as blocks:
                data, manifest, infohash = build.build(
                    job, key, trackers, name, blocks, max_download_rate, saved=saved_checkpoint
                )
                user.torrent_size_or_fail(data)
                block_proofs = proofs.answer(key, data, blocks)
                return data, manifest, infohash, block_proofs

        try:
            data, manifest, infohash, block_proofs = _attempt(saved)
        except (ValueError, RuntimeError) as e:
            # A checkpoint that does not check out (corrupt block hashes, an unrestorable SHA-256 state)
            # is discarded rather than aborting the run: rebuild from scratch. A save failure (OSError) is
            # not a checkpoint failure: it passes straight through to the local-failure arm, which releases
            # the lease but keeps the checkpoint for the next run.
            if not any(saved):
                raise
            print(f"    Discarded unusable checkpoint ({e}); rebuilding from scratch.")
            # The sidecar is closed by _attempt's `with` block before this unlinks it, so clearing
            # files cannot leave an open handle pointing at an unlinked path.
            checkpoint.clear_files(name)
            data, manifest, infohash, block_proofs = _attempt(([], None))
    except WorkUnreachable:
        raise
    except (WorkError, user.SeedError) as e:
        state.clear(name, files=not isinstance(e, LeaseLost))
        _release(key, job)
        raise
    except (OSError, RuntimeError):
        # A local failure in the job path (an unreadable file, a full disk on the checkpoint, an
        # unrestorable SHA-256 state rebuilt only to fail again) is not a lease failure: give the lease
        # back so the site can offer the row again, keep the checkpoint for the next run, and let the
        # caller turn it into a clean message instead of a traceback.
        with contextlib.suppress(Exception):
            _release(key, job)
        raise
    status, answer = site.complete(key, job["leaseId"], data, manifest, block_proofs)
    if site.transient(status):
        raise WorkUnreachable(f"could not submit the torrent: {_said(answer, 'the site could not be reached')}")
    # A 200 body answers only when the site served the request: ok with a known status and no error key.
    # Anything else (empty or non-dict body, error key, unexpected status) is not listed.
    if (
        status == 200
        and isinstance(answer, dict)
        and answer.get("ok") is True
        and not answer.get("error")
        and answer.get("status") in ("approved", "already_listed", "pending")
    ):
        state.clear(name, files=True)
        # already_listed: the same files are listed under another infohash, which the site returns.
        if answer.get("status") == "already_listed":
            print(f"    Already listed: {API}/{job['repoId']} ({answer.get('infohash', '')})")
        else:
            ui.aligned([("listed", f"{API}/{job['repoId']}"), ("infohash", infohash)])
        return True
    if status == 200:
        # The site answered 200 but not with a listing: a refused job. Release the lease and clear the
        # checkpoint, as the other refused paths do, so the next poll can take the next job; keeping the
        # checkpoint would re-submit the refused lease forever.
        _release(key, job)
        state.clear(name, files=True)
        print(f"    Not listed (unexpected 200 body): {answer!r}")
        return False
    # A refused job: clear the checkpoint and release the lease, so the next poll can take the next job
    # instead of holding this one for the lease's 10-minute lapse.
    _release(key, job)
    state.clear(name, files=True)
    print(f"    Not listed ({status}): {_said(answer, 'request failed')}")
    return False


def _said(answer, default):
    """The site's error text, or default. An answer body is JSON the site chose, so it is not guaranteed to be
    an object: a string, a list or a number is a body this client can report but cannot read fields from."""
    return answer.get("error", default) if isinstance(answer, dict) else default


def _work_once(key, trackers, name, max_bytes=None, max_download_rate=None):
    """Take one new job. Returns None if none was queued, else True if listed, False if refused."""
    status, job = site.lease(key, name, max_bytes)
    if status == 204:
        return None
    if status == 409:
        lease_id = site.held_lease_id(job)
        try:
            saved = state.load(name) if lease_id else None
        except OSError as error:
            raise user.SeedError(str(error)) from error
        if saved and saved.get("leaseId") == lease_id:
            print(f"Resuming saved lease for {saved['job'].get('repoId', 'model')}.")
            resumed = _resume_once(key, trackers, name, saved, max_bytes, max_download_rate)
            if resumed is None:
                # The saved lease expired between the 409 and renew. Let the main loop pause and ask for the next
                # job; retrying at once would spin.
                return False
            return resumed
        if lease_id is None:
            # 409 without a lease this client can name: nothing to wait out, so keep the shared curve.
            raise WorkUnreachable(f"lease refused (409): {_said(job, 'lease already held')}")
        raise LeaseHeld(f"lease refused (409): {_said(job, 'lease already held')}; no checkpoint here names it")
    if site.transient(status):
        raise WorkUnreachable(f"lease refused ({status}): {_said(job, 'request failed')}")
    if status != 200:
        raise user.SeedError(f"lease refused ({status}): {(job or {}).get('error', 'request failed')}")
    return _process_job(job, key, trackers, name, max_bytes, max_download_rate)


def _resume_once(key, trackers, name, saved, max_bytes=None, max_download_rate=None):
    """Renew and process the saved job. Returns None if the saved lease expired."""
    try:
        _job_size(saved["job"], max_bytes)
    except Oversize:
        state.clear(name)
        raise
    status, answer = site.renew(key, saved["leaseId"], name=name)
    if status in {401, 403, 404, 410}:
        state.clear(name, files=False)  # keep finished-file and piece checkpoints for a later lease
        reason = "expired" if status == 410 else f"could not be renewed ({status})"
        print(f"Saved lease checkpoint {state.lease_path(name)} {reason}; taking a new job.", file=sys.stderr)
        return None
    if site.transient(status):
        raise WorkUnreachable(_said(answer, f"lease renewal failed ({status})"))
    if status != 200:
        raise user.SeedError(f"could not resume lease ({status}): {_said(answer, 'request failed')}")
    print(f"Resuming {saved['job'].get('repoId', 'saved job')}.")
    return _process_job(saved["job"], key, trackers, name, max_bytes, max_download_rate)


def run(args):
    user.YES = args.yes
    try:
        key = user.load_key()
        _consent()
    except user.SeedError as e:
        sys.exit(f"error: {e}")
    if args.clear_progress:
        try:
            checkpoint.clear_files(args.name)
        except OSError as e:
            sys.exit(f"error: could not remove progress checkpoint: {e}")
        print("Discarded saved progress hashes for this worker; the saved lease was not changed.")
    trackers = api.trackers(key)
    max_bytes = None if args.max_size is None else args.max_size * 1024**3
    max_download_rate = None if args.max_download_rate is None else args.max_download_rate * 1_000_000
    try:
        with state.lock(args.name):
            return _run_locked(args, key, trackers, max_bytes, max_download_rate)
    except state.CheckpointLocked:
        label = args.name or "default"
        sys.exit(f"error: worker {label} already has an active checkpoint lock; stop it or choose another --name")


def _step(args, loop, key, trackers, max_bytes, max_download_rate):
    """Run one poll and turn its result into the next typed verdict. Exits via sys.exit on the failure paths
    exactly as the loop always has; the loop owns the sleep and the print."""
    backoff = loop.backoff
    try:
        if loop.pending:
            listed = _resume_once(key, trackers, args.name, loop.pending, max_bytes, max_download_rate)
            if listed is None:
                # The site answered, so the site is not unreachable: this saved lease cannot be kept
                # (expired, refused, or not renewable). Reset the pause before asking for the next job.
                return Outcome(NextAction.RETRY, LoopState(None, backoff.reset()))
            loop = LoopState(None, backoff)
        else:
            listed = _work_once(key, trackers, args.name, max_bytes, max_download_rate)
    except LeaseHeld as e:
        if args.once:
            sys.exit(f"error: {e}")
        # A lease poll may count as activity, so retrying inside the lapse can hold the lease open forever: wait
        # it out in one go, sending nothing, so the next poll cannot refresh it. There is no lease checkpoint to
        # carry here: one present at startup is resumed before the loop, so this arm only ever runs without one.
        return Outcome(
            NextAction.RETRY,
            LoopState(None, backoff.reset()),
            message=f"error: {e}. Asking again in {LEASE_HELD_PAUSE} s.",
            sleep=LEASE_HELD_PAUSE,
            stderr=True,
        )
    except (WorkUnreachable, Oversize) as e:
        try:
            pending = state.load(args.name)
        except OSError as state_error:
            sys.exit(f"error: {state_error}")
        if args.once:
            sys.exit(f"error: {e}")
        # None is a failed job: the site is down or busy, this lane still holds a lease, or the site offered
        # a row this run won't take. Pause and ask again, doubling up to the cap.
        return Outcome(
            NextAction.RETRY,
            LoopState(pending, backoff.escalate()),
            message=f"error: {e}. Checking again in {backoff.seconds} s.",
            sleep=backoff.seconds,
            stderr=True,
        )
    except (OSError, RuntimeError) as e:
        # A local failure (disk full, unreadable files): the lease is already released, the checkpoint is
        # kept; a traceback would only hide the cause. Run `pf work` again once the machine is back.
        sys.exit(f"error: {e}")
    except WorkError as e:
        if args.once:
            sys.exit(f"error: {e}")
        # The lease is cleared and given back on a best-effort release, so the site may offer the same
        # row again at once. Pause before asking, the way the Oversize arm above already does: retrying
        # at once only spins. Both arms share `backoff`, so failures of either kind escalate together.
        return Outcome(
            NextAction.RETRY,
            LoopState(None, backoff.escalate()),
            message=f"error: {e}. Taking the next job in {backoff.seconds} s.",
            sleep=backoff.seconds,
            stderr=True,
        )
    except user.SeedError as e:
        sys.exit(
            f"error: {e}. The lease lapses after 10 minutes without renewal; the request then returns to the queue."
        )
    if listed is None:
        if args.once:
            return Outcome(
                NextAction.EXIT, LoopState(None, backoff.reset()), message="No work is queued right now.", exit_code=0
            )
        return Outcome(
            NextAction.RETRY,
            LoopState(None, backoff.reset()),
            message=f"Nothing queued. Checking again in {args.idle} s.",
            sleep=args.idle,
        )
    if listed is False:
        if args.once:
            return Outcome(NextAction.EXIT, LoopState(None, backoff.reset()), exit_code=1)
        # A clean run that did not list the job (a refused complete, an expired saved lease): the site
        # answered, so the pause resets only on a listed job. Pause before asking for the next job.
        return Outcome(
            NextAction.RETRY,
            LoopState(None, backoff.escalate()),
            message=f"Job not listed. Taking the next job in {backoff.seconds} s.",
            sleep=backoff.seconds,
            stderr=True,
        )
    # A listed job answered the site: the pause resets.
    if args.once:
        return Outcome(NextAction.EXIT, LoopState(None, backoff.reset()), exit_code=0)
    return Outcome(NextAction.RETRY, LoopState(None, backoff.reset()))


def _run_locked(args, key, trackers, max_bytes, max_download_rate):
    try:
        pending = state.load(args.name)
    except OSError as e:
        sys.exit(f"error: {e}")
    loop = LoopState(pending=pending)
    while True:
        outcome = _step(args, loop, key, trackers, max_bytes, max_download_rate)
        if outcome.message:
            print(outcome.message, file=sys.stderr if outcome.stderr else None)
        if outcome.sleep is not None:
            time.sleep(outcome.sleep)
        if outcome.action is NextAction.EXIT:
            return outcome.exit_code
        loop = outcome.state
