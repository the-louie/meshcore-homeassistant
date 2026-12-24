"""Keys: the owner's Ed25519 seed, its public key, and MeshCore's key exchange.

From mccontrol-cli `mccontrol/envelope.py` (key_from_seed, public_key_hex, node_key, x25519,
montgomery_u, _b64/_unb64) and `mccontrol/mcc3.py` (shared_secret).
"""

from __future__ import annotations

import base64
import hashlib

from Crypto.PublicKey import ECC

KEY_HEX_LEN = 64
NODE_HEX_LEN = 8

_P = 2**255 - 19
_A24 = 121665
_B64URL = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


# The library loads its Ed25519 code at the first key. Done here, so that the file is read while
# Home Assistant imports the integration (outside its event loop) and not at the first key.
ECC.construct(curve="Ed25519", seed=bytes(32))


class KeyFormatError(ValueError):
    """A key that is not one. Never carries the seed."""


def _seed(seed_hex: str) -> bytes:
    try:
        seed = bytes.fromhex(seed_hex.strip())
    except ValueError:
        raise KeyFormatError("the key must be hexadecimal") from None
    if len(seed) != 32:
        raise KeyFormatError(f"the key must be 32 bytes, got {len(seed)}")
    return seed


def key_from_seed(seed_hex: str):
    return ECC.construct(curve="Ed25519", seed=_seed(seed_hex))


def public_key_hex(seed_hex: str) -> str:
    """The 64 upper-case hex characters of the seed's public key."""
    return key_from_seed(seed_hex).public_key().export_key(format="raw").hex().upper()


def node_key(value: str) -> str | None:
    """The whole key in upper case, or None when `value` is not 64 hex characters."""
    text = (value or "").strip().upper()
    if len(text) != KEY_HEX_LEN or any(c not in "0123456789ABCDEF" for c in text):
        return None
    return text


def x25519(scalar: bytes, u: bytes) -> bytes:
    """RFC 7748 X25519 on raw bytes: the scalar clamped, u's top bit masked, the ladder."""
    k = bytearray(scalar)
    k[0] &= 248
    k[31] &= 127
    k[31] |= 64
    k = int.from_bytes(k, "little")
    x1 = int.from_bytes(u, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in range(254, -1, -1):
        bit = (k >> t) & 1
        swap ^= bit
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a, b = (x2 + z2) % _P, (x2 - z2) % _P
        aa, bb = a * a % _P, b * b % _P
        e = (aa - bb) % _P
        c, d = (x3 + z3) % _P, (x3 - z3) % _P
        da, cb = d * a % _P, c * b % _P
        x3, z3 = (da + cb) ** 2 % _P, x1 * (da - cb) ** 2 % _P
        x2, z2 = aa * bb % _P, e * (aa + _A24 * e) % _P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")


def montgomery_u(ed_public: bytes) -> bytes:
    """The Montgomery u of an Ed25519 public key, u = (1+y)/(1-y) mod p."""
    y = int.from_bytes(ed_public, "little") & ((1 << 255) - 1)
    return ((1 + y) * pow((1 - y) % _P, _P - 2, _P) % _P).to_bytes(32, "little")


def shared_secret(seed_hex: str, peer_key_hex: str) -> bytes:
    """S: MeshCore's `ed25519_key_exchange` from our seed and the peer's public key."""
    peer = node_key(peer_key_hex)
    if peer is None:
        raise KeyFormatError("a node is named by its whole public key, 64 hex characters")
    scalar = hashlib.sha512(_seed(seed_hex)).digest()[:32]
    return x25519(scalar, montgomery_u(bytes.fromhex(peer)))


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def unb64(text: str | bytes) -> bytes:
    """Base64url without padding, or ValueError."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("ascii", "replace")
    if not text or any(c not in _B64URL for c in text) or len(text) % 4 == 1:
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
