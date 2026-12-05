"""pf dedupe: compare duplicates and apply hardlink replacement."""

import contextlib
import os
import sys


def _unpinned_reclaim(files):
    """Bytes a per-repo duplicate group could reclaim: every file after the keep one, unless pinned by other
    hardlinks (whose inodes survive the replacement, so they reclaim nothing)."""
    return sum(size for _, _, size, nlink in files[1:] if nlink <= 1)


def _same_file(a, b):
    try:
        sa, sb = a.stat(), b.stat()
        return sa.st_ino == sb.st_ino and sa.st_dev == sb.st_dev
    except OSError:
        return False


def _find_duplicates(by_digest, shared):
    """Find shared-store duplicates and cross-repo / per-repo duplicate groups.

    Returns (dups, per_repo_dups): dups is a list of (repo, blob, size, sha256, nlink);
    per_repo_dups maps digest -> [(repo, keep_blob, size, nlink), (repo, blob, size, nlink), ...]
    with the keep file first. Blobs already hardlinked to the keep file are excluded.
    """
    # Shared-store duplicates: per-repo blobs whose content is already in the store.
    # Blobs already hardlinked to the shared blob are not reclaimable.
    dups = []
    for digest, files in by_digest.items():
        target = shared.get(digest)
        if target is None:
            continue
        target_path, _target_size, _target_nlink = target
        for repo_name, blob, size, nlink in files:
            if _same_file(target_path, blob):
                continue
            dups.append((repo_name, blob, size, digest, nlink))

    # Cross-repo / per-repo duplicates: same content across per-repo blobs, not
    # already covered by the shared store. Skip blobs already hardlinked to the keep file.
    per_repo_dups = {}
    for digest, files in by_digest.items():
        if digest in shared or len(files) < 2:
            continue
        files = sorted(files, key=lambda f: (f[0], str(f[1])))
        keep_blob = files[0][1]
        dup_files = [(r, b, s, n) for r, b, s, n in files[1:] if not _same_file(keep_blob, b)]
        if dup_files:
            per_repo_dups[digest] = [files[0], *dup_files]
    return dups, per_repo_dups


def _link_to(target_path, blob):
    if _same_file(target_path, blob):
        return True
    try:
        before = blob.stat()
    except OSError as e:
        print(f"skip {blob}: {e}", file=sys.stderr)
        return False
    tmp = blob.with_name(blob.name + ".dedupe-tmp")
    with contextlib.suppress(OSError):
        tmp.unlink()
    try:
        os.link(target_path, tmp)
    except OSError as e:
        print(f"skip {blob}: {e}", file=sys.stderr)
        return False
    try:
        after = blob.stat()
    except OSError as e:
        print(f"skip {blob}: {e}", file=sys.stderr)
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False
    # The file changed between our check and the link: keep the original.
    if after.st_ino != before.st_ino or after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
        print(f"skip {blob}: file changed during dedupe", file=sys.stderr)
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False
    try:
        tmp.replace(blob)
    except OSError as e:
        print(f"skip {blob}: {e}", file=sys.stderr)
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False
    if not _same_file(target_path, blob):
        print(f"skip {blob}: replacement did not take effect", file=sys.stderr)
        return False
    return True


def _apply_dedupe(dups, per_repo_dups, shared, reclaim, per_repo_reclaim, pinned_dup_files, pinned_per_repo_files):
    applied_dups = 0
    applied_per_repo = 0

    # Shared-store duplicates first, then cross-repo / per-repo duplicates.
    # Pinning blobs (another hardlink keeps the old inode alive) reclaim 0 bytes: leave them.
    unpinned_dups = [d for d in dups if d[4] <= 1]
    for _repo_name, blob, _size, digest, _nlink in unpinned_dups:
        target_path, _, _ = shared[digest]
        applied_dups += _link_to(target_path, blob)

    unpinned_groups = []
    for digest, files in per_repo_dups.items():
        keep = files[0][1]
        dup_files = [(r, b, s, n) for r, b, s, n in files[1:] if n <= 1]
        unpinned_groups.append((digest, files[0], dup_files))
        for _repo_name, blob, _size, _nlink in dup_files:
            applied_per_repo += _link_to(keep, blob)

    total_unpinned_per_repo = sum(len(dups_) for _d, _k, dups_ in unpinned_groups)
    print(
        f"hardlinked {applied_dups}/{len(unpinned_dups)} shared-store duplicate(s) and {applied_per_repo}/{total_unpinned_per_repo} cross-repo / per-repo duplicate(s); ~{reclaim + per_repo_reclaim:,} bytes reported reclaimable"
    )
    if pinned_dup_files or pinned_per_repo_files:
        print(
            f"left {pinned_dup_files + pinned_per_repo_files} pinned file(s) as-is (other hardlinks keep their inodes alive)"
        )
    return applied_dups, applied_per_repo
