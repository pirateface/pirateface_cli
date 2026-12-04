"""Ed25519 (RFC 8032): only the public key is computed here; libtorrent signs with the expanded secret key."""

import hashlib

_P = 2**255 - 19
_D = -121665 * pow(121666, -1, _P) % _P
_BASE = (
    15112221349535400772501151409588531511454012693041857206046113283949847762202,
    46316835694926478169428394003475163141307993866256225615783033603165251855960,
)


def _point_add(p, q):
    a = (p[1] - p[0]) * (q[1] - q[0]) % _P
    b = (p[1] + p[0]) * (q[1] + q[0]) % _P
    c = 2 * p[3] * q[3] * _D % _P
    d = 2 * p[2] * q[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _public_key(scalar):
    acc, add = (0, 1, 1, 0), (_BASE[0], _BASE[1], 1, _BASE[0] * _BASE[1] % _P)
    while scalar:
        if scalar & 1:
            acc = _point_add(acc, add)
        add, scalar = _point_add(add, add), scalar >> 1
    z = pow(acc[2], -1, _P)
    x, y = acc[0] * z % _P, acc[1] * z % _P
    return (y | (x & 1) << 255).to_bytes(32, "little")


def keypair(seed):
    """(64-byte expanded secret key as libtorrent wants it, 32-byte public key) for a 32-byte Ed25519 seed."""
    h = bytearray(hashlib.sha512(seed).digest())
    h[0] &= 248
    h[31] &= 63
    h[31] |= 64
    return bytes(h), _public_key(int.from_bytes(h[:32], "little"))
