"""What the nodes and the command server do, for tests only: seal an alive message, seal and
sign an announce, publish a store entry. From mccontrol-cli `mccontrol/mcc3.py` (seal_alive,
seal_announce, sign_announce, seal_node_entry); test_vectors.py proves them byte for byte."""

from __future__ import annotations

import struct

from Crypto.Signature import eddsa

from custom_components.meshcore_homeassistant.lou import keys, mcc3


def _lp(text: str, limit: int) -> bytes:
    data = text.encode("utf-8")
    if len(data) > limit:
        data = data[:limit].decode("utf-8", "ignore").encode("utf-8")
    return bytes([len(data)]) + data


def _pad(data: bytes, size: int) -> bytes:
    assert len(data) <= size
    return data + bytes(size - len(data))


def seal_alive(key: bytes, f: dict, nonce: bytes) -> str:
    plain = (
        struct.pack("<IIIIII", f["boot"], f["sequence"], f["uptime"], f["clock"], f["last_counter"], f["interval"])
        + bytes([f["flags"], f["mesh"]])
        + bytes.fromhex(f["fingerprint"])
        + bytes([f["via"], 0])
        + _lp(f["version"], 31)
        + _lp(f["region"].lower(), 29)
        + _lp(f["name"], 32)
    )
    header = bytes([mcc3.KIND_ALIVE]) + nonce
    sealed, tag = mcc3._aead(key, nonce, header).encrypt_and_digest(_pad(plain, mcc3.ALIVE_PLAIN))
    return keys.b64(header + sealed + tag)


def seal_announce(key: bytes, command_key_hex: str, node_key_hex: str, f: dict) -> bytes:
    node = bytes.fromhex(node_key_hex)
    plain = (
        struct.pack("<IIIBH", f["uptime"], f["clock"], f["last_counter"], f["flags"], f["battery_mv"])
        + _lp(f["version"], mcc3.ANNOUNCE_MAX_VERSION)
        + _lp(f["name"], mcc3.ANNOUNCE_MAX_NAME)
    )
    head = (
        node[:1]
        + node
        + bytes([mcc3.KIND_ANNOUNCE])
        + mcc3.owner_tag(command_key_hex, node_key_hex, f["boot"], f["sequence"])
        + struct.pack("<II", f["boot"], f["sequence"])
    )
    nonce = bytes(4) + struct.pack("<II", f["boot"], f["sequence"])
    sealed, tag = mcc3._aead(key, nonce, head[1:]).encrypt_and_digest(_pad(plain, mcc3.ANNOUNCE_SEALED))
    return head + sealed + tag[: mcc3.ANNOUNCE_TAG]


def sign_announce(node_seed_hex: str, body: bytes) -> bytes:
    sig = eddsa.new(keys.key_from_seed(node_seed_hex), "rfc8032").sign(mcc3.ANN_LABEL + body[1:mcc3.ANNOUNCE_SIZE])
    return body + sig


def seal_node_entry(announce: bytes, catchers=()) -> str:
    out = bytes([mcc3.KIND_NODE]) + announce[1:] + bytes([len(catchers)])
    for c in catchers:
        out += bytes.fromhex(c["key"]) + struct.pack("<IbBBB", c["arrival"], c["snr"], c["hops"], c["via"], c["list"])
    return keys.b64(out)


def announce_entry(owner_seed: str, node_seed: str, fields: dict, catchers=()) -> str:
    """A store entry for `node_seed`'s announce, sealed to `owner_seed`'s command key."""
    owner = keys.public_key_hex(owner_seed)
    node = keys.public_key_hex(node_seed)
    k = mcc3.malive_key(keys.shared_secret(owner_seed, node), node)
    return seal_node_entry(sign_announce(node_seed, seal_announce(k, owner, node, fields)), catchers)


def alive_payload(owner_seed: str, node_key_hex: str, fields: dict, nonce: bytes = bytes(12)) -> str:
    return seal_alive(mcc3.alive_key(keys.shared_secret(owner_seed, node_key_hex), node_key_hex), fields, nonce)
