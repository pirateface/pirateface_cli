"""The BEP 44 key of a repo id: everyone who knows the id derives the same keypair and target."""

import hashlib
import hmac

from pirateface._internal.regex import REPO_STRICT

SALT = b"pf-keep/v1"
_KEY_INFO = b"pirateface/keep/v1"
_HF = "https://huggingface.co/"


def normalize(repo):
    """author/model as the key sees it, or ValueError."""
    r = repo.strip()
    if r.lower().startswith(_HF):
        r = r[len(_HF) :]
    r = r.strip("/").lower()
    if not REPO_STRICT.fullmatch(r):
        raise ValueError(f"{repo} is not a repo id (author/model)")
    return r


def repo_seed(repo):
    """HKDF-SHA256 (RFC 5869, no salt) of the normalized repo id: the same 32 bytes for everyone."""
    prk = hmac.new(b"\0" * 32, repo.encode(), hashlib.sha256).digest()
    return hmac.new(prk, _KEY_INFO + b"\1", hashlib.sha256).digest()


def target(public_key):
    return hashlib.sha1(public_key + SALT).hexdigest()  # BEP 44: where a salted mutable item is stored
