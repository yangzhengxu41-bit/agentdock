"""Zero-dependency pure-Python RFC 8032 Ed25519 signing and verification.

Used by AgentDock Pro offline license verification so neither the open-source
Core nor end-user machines require installing `cryptography` / `libnacl` / OpenSSL.

Reference: RFC 8032 Section 5.1 (Ed25519), Section 7.1 (official test vectors).
"""

from __future__ import annotations

import hashlib
import os

_B = 256
_Q = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493


def _h(m: bytes) -> bytes:
    return hashlib.sha512(m).digest()


def _inv(x: int) -> int:
    return pow(x, _Q - 2, _Q)


_D = (-121665 * _inv(121666)) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * _inv(_D * y * y + 1) % _Q
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = (x * _I) % _Q
    if x % 2 != 0:
        x = _Q - x
    return x


_BY = (4 * _inv(5)) % _Q
_BX = _xrecover(_BY)
# Extended twisted Edwards coordinates: (X, Y, Z, T) where x = X/Z, y = Y/Z, x*y = T/Z
_BASE = (_BX, _BY, 1, (_BX * _BY) % _Q)
_NEUTRAL = (0, 1, 1, 0)


def _point_add(p: tuple[int, int, int, int], q: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _Q
    b = ((y1 + x1) * (y2 + x2)) % _Q
    c = (2 * _D * t1 * t2) % _Q
    d = (2 * z1 * z2) % _Q
    e = (b - a) % _Q
    f = (d - c) % _Q
    g = (d + c) % _Q
    h = (b + a) % _Q
    return ((e * f) % _Q, (g * h) % _Q, (f * g) % _Q, (e * h) % _Q)


def _scalarmult(p: tuple[int, int, int, int], e: int) -> tuple[int, int, int, int]:
    res = _NEUTRAL
    cur = p
    while e > 0:
        if e & 1:
            res = _point_add(res, cur)
        cur = _point_add(cur, cur)
        e >>= 1
    return res


def _encode_point(p: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = p
    zi = _inv(z)
    xp = (x * zi) % _Q
    yp = (y * zi) % _Q
    bits = yp | ((xp & 1) << 255)
    return bits.to_bytes(32, "little")


def _decode_point(s: bytes) -> tuple[int, int, int, int] | None:
    if len(s) != 32:
        return None
    raw = int.from_bytes(s, "little")
    y = raw & ((1 << 255) - 1)
    if y >= _Q:
        return None
    x_sign = (raw >> 255) & 1
    x2 = ((y * y - 1) * _inv(_D * y * y + 1)) % _Q
    if x2 == 0:
        if x_sign:
            return None
        return (0, y, 1, 0)
    x = pow(x2, (_Q + 3) // 8, _Q)
    if (x * x - x2) % _Q != 0:
        x = (x * _I) % _Q
    if (x * x - x2) % _Q != 0:
        return None
    if (x & 1) != x_sign:
        x = _Q - x
    return (x, y, 1, (x * y) % _Q)


def _clamp_scalar(digest_first_32: bytes) -> int:
    a = bytearray(digest_first_32)
    a[0] &= 248
    a[31] &= 127
    a[31] |= 64
    return int.from_bytes(a, "little")


def generate_keypair(seed: bytes | None = None) -> tuple[bytes, bytes]:
    """Return `(private_seed_32, public_key_32)`."""
    sk = seed if seed is not None else os.urandom(32)
    if len(sk) != 32:
        raise ValueError("Ed25519 private seed must be exactly 32 bytes")
    digest = _h(sk)
    a = _clamp_scalar(digest[:32])
    pk = _encode_point(_scalarmult(_BASE, a))
    return sk, pk


def public_key_from_seed(private_seed: bytes) -> bytes:
    """Derive the 32-byte Ed25519 public key from a 32-byte private seed."""
    _, pk = generate_keypair(private_seed)
    return pk


def sign(private_seed: bytes, message: bytes) -> bytes:
    """Sign `message` with a 32-byte Ed25519 `private_seed`, returning 64-byte signature."""
    if len(private_seed) != 32:
        raise ValueError("Ed25519 private seed must be exactly 32 bytes")
    digest = _h(private_seed)
    a = _clamp_scalar(digest[:32])
    prefix = digest[32:]
    pk = _encode_point(_scalarmult(_BASE, a))

    r = int.from_bytes(_h(prefix + message), "little") % _L
    r_enc = _encode_point(_scalarmult(_BASE, r))
    k = int.from_bytes(_h(r_enc + pk + message), "little") % _L
    s = (r + k * a) % _L
    return r_enc + s.to_bytes(32, "little")


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a 64-byte Ed25519 `signature` over `message` under `public_key`."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    r_bytes = signature[:32]
    s_int = int.from_bytes(signature[32:], "little")
    if s_int >= _L:
        return False
    pk_pt = _decode_point(public_key)
    r_pt = _decode_point(r_bytes)
    if pk_pt is None or r_pt is None:
        return False
    k = int.from_bytes(_h(r_bytes + public_key + message), "little") % _L
    lhs = _scalarmult(_BASE, s_int)
    rhs = _point_add(r_pt, _scalarmult(pk_pt, k))
    return _encode_point(lhs) == _encode_point(rhs)
