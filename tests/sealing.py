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


def _battery_byte(mv) -> int:
    """mccontrol-cli `mcc3.alive_battery_byte`: 0 for no reading, else 1..255."""
    if not mv:
        return 0
    return max(1, min(255, (mv - mcc3.ALIVE_BATTERY_BASE_MV) // mcc3.ALIVE_BATTERY_STEP_MV))


def seal_alive(key: bytes, f: dict, nonce: bytes) -> str:
    plain = (
        struct.pack("<IIIIII", f["boot"], f["sequence"], f["uptime"], f["clock"], f["last_counter"], f["interval"])
        + bytes([f["flags"], f["mesh"]])
        + bytes.fromhex(f["fingerprint"])
        + bytes([f["via"], _battery_byte(f.get("battery_mv"))])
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


# -- the node's side of a command (mccontrol-cli `mcc3.open_command`, `mcc3.seal_result`) ----


def node_cmd_key(node_seed: str, command_key_hex: str) -> bytes:
    """K_cmd from the node's side: its identity seed and the owner's command key."""
    node = keys.public_key_hex(node_seed)
    return mcc3.cmd_key(keys.shared_secret(node_seed, command_key_hex), node)


def open_command(node_seed: str, command_key_hex: str, payload) -> dict:
    """What the node does before its policy checks: open the seal, verify the signature over
    its own key and the MQTT road. `{counter, expiry, rid, command}`, or Refused."""
    raw = keys.unb64(payload)
    if len(raw) not in mcc3.COMMAND_SIZES or raw[0] != mcc3.KIND_COMMAND or raw[1] != 0:
        raise mcc3.Refused("bad-fields")
    header, body, tag = raw[:14], raw[14:-16], raw[-16:]
    try:
        plain = mcc3._aead(node_cmd_key(node_seed, command_key_hex), header[2:], header).decrypt_and_verify(body, tag)
    except ValueError:
        raise mcc3.Refused("sig-invalid") from None
    counter, expiry = struct.unpack_from("<II", plain, 0)
    rid, sig, data = plain[8:24], plain[24:88], plain[88:].rstrip(b"\0")
    node = keys.public_key_hex(node_seed)
    try:
        eddsa.new(eddsa.import_public_key(bytes.fromhex(command_key_hex)), "rfc8032").verify(
            mcc3.signed_bytes(node, mcc3.ROAD_MQTT, 0, counter, expiry, rid, data), sig
        )
    except ValueError:
        raise mcc3.Refused("sig-invalid") from None
    return {"counter": counter, "expiry": expiry, "rid": rid, "command": data.decode("utf-8")}


def seal_result(k_cmd: bytes, counter: int, code: int, clock: int, command: str, reply: str, nonce: bytes = bytes(12)) -> str:
    cmd = command.encode("utf-8")
    body = struct.pack("<IBIB", counter, code, clock, len(cmd)) + cmd + reply.encode("utf-8")
    size = next(p for p in mcc3.RESULT_PADS if len(body) <= p)
    header = bytes([mcc3.KIND_RESULT]) + nonce
    sealed, tag = mcc3._aead(k_cmd, nonce, header).encrypt_and_digest(_pad(body, size))
    return keys.b64(header + sealed + tag)
