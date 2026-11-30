"""The broker login: a JWT made with a throwaway Ed25519 key, the way a node signs in.

From mccontrol-cli `mccontrol/token.py`. The key is drawn at random once per run of the
integration and never derived from the owner's command key, so the broker sees no owner.

    username   v1_<64 upper-case hex of the login public key>
    password   <b64url(header)>.<b64url(payload)>.<128 upper-case hex Ed25519 signature>
"""

from __future__ import annotations

import base64
import json
import secrets
import time

from Crypto.Signature import eddsa

from . import keys

LIFETIME_SECS = 86400
CLIENT = "meshcore-homeassistant"
USERNAME_PREFIX = "v1_"


def new_login_seed() -> str:
    return secrets.token_hex(32)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"))


def username(seed_hex: str) -> str:
    return USERNAME_PREFIX + keys.public_key_hex(seed_hex)


def make(seed_hex: str, audience: str, now: float | None = None, lifetime: int = LIFETIME_SECS) -> str:
    """The token for `audience` (the broker's host name), as the password string."""
    now = int(time.time() if now is None else now)
    header = _b64url(_compact({"alg": "Ed25519", "typ": "JWT"}).encode())
    payload = _b64url(
        _compact(
            {
                "publicKey": keys.public_key_hex(seed_hex),
                "aud": audience,
                "iat": now,
                "exp": now + lifetime,
                "client": CLIENT,
            }
        ).encode()
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = eddsa.new(keys.key_from_seed(seed_hex), "rfc8032").sign(signing_input)
    return f"{header}.{payload}.{signature.hex().upper()}"
