"""pf dedupe: content hashing of pre-filtered entries."""

from collections import defaultdict

from pirateface._internal.hash import sha256_file
from pirateface.dedupe.candidates import _hash_candidates


def _hash_entries(entries, errors):
    """Hash pre-filtered entries; return (shared, by_digest).

    shared maps content sha256 -> (store path, size); by_digest maps content
    sha256 -> [(repo_name, path, size), ...] for per-repo blobs.
    """
    by_digest = defaultdict(list)
    shared = {}
    for path, size, _dev, _ino, kind, repo_name, nlink in _hash_candidates(entries):
        try:
            digest = sha256_file(path)
        except OSError as e:
            errors.append(f"{repo_name or 'shared store'}: {e}")
            continue
        if kind == "shared":
            shared[digest] = (path, size, nlink)
        else:
            by_digest[digest].append((repo_name, path, size, nlink))
    return shared, by_digest
