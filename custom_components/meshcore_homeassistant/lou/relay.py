"""A command to a node without Wi-Fi: the owner's signed mesh request, handed to one of the owner's
own nodes that relays (`mcc/cmd/<RELAY KEY>`), and the node's sealed answer back inside the relay's
result (`mcc/r/<RID>`). mccontrol-spec `docs/wire-format-mcc3.md`.

Nothing here connects or sends. From mccontrol-cli `mccontrol/mcc3.py` (seal_mesh_request,
open_mesh_response, seal_forward, open_forward_result); `tests/test_relay.py` pins it to the
`mesh_requests`, `mesh_responses`, `forwards` and `forward_results` vectors.

    K_mesh   HKDF-SHA256(S of the target, salt empty, "mcc3/mesh/" + KEY)   the request on the air
    K_cmd    of the target                                                   its answer
    K_fwd    HKDF-SHA256(S of the relay, salt empty, "mcc3/fwd/" + KEY)      the forward and its result
"""

from __future__ import annotations

import secrets
import struct

from Crypto.Cipher import ChaCha20
from Crypto.Signature import eddsa

from . import keys, mcc3

INFO_MESH, INFO_FWD = "mcc3/mesh/", "mcc3/fwd/"
ROAD_MESH = 0x01
KIND_FORWARD, KIND_FORWARD_RESULT = 0x46, 0x66  # "F", "f"
MESH_SUBTYPE = 0xC2
FLAG_ZERO_HOP = 0x02  # the target answers once, straight to a relay that is its neighbour
COMMAND_FIELD = 58  # filled with zeros, always at least one
MAX_COMMAND = COMMAND_FIELD - 1
BODY = 132  # a request from its sub-type byte on
PATH_ROOM, RESULT_PATH_ROOM = 57, 64
RESULT_PLAIN, MAX_RESPONSE = 256, 167
RESULT_SIZE = 1 + mcc3.NONCE_LEN + RESULT_PLAIN + mcc3.TAG_LEN  # 285
PATH_NONE, SNR_NONE = 0xFF, -128
BLOCK = 16  # the mesh hands a message over filled with zeros to this many bytes
RESPONSE_MIN = 1 + mcc3.NONCE_LEN + 9 + mcc3.TAG_LEN

ROUTE_DIRECT, ROUTE_FLOOD = 0, 1  # a flood stays within the relay's home region
ANSWERED, NO_ANSWER, REPLAY = 0, 1, 4
ALIVE = "alive"  # const.SOURCE_ALIVE: a node that sends alive messages is on MQTT
ONLINE_SECS = 40 * 60  # a node with Wi-Fi says it is alive every 15 minutes: two may be lost
STATUSES = (
    "answered", "no-answer", "off", "expired", "replay", "bad-body", "busy", "rate-limited", "clock-unset",
    "send-failed", "guest-cap", "guests-full", "target-cap",
)  # fmt: skip
# Why nothing was sent, for a person. Not here: a status from a newer relay, and REPLAY, which a relay also
# answers to the second copy of a forward that it did send.
NOT_SENT = {
    2: "relaying is off on it",
    3: "it got the request too late, or its clock and Home Assistant's disagree",
    5: "it did not accept the request",
    6: "it is waiting for the answer to another command; try again in two minutes",
    7: "it has used its airtime for now; try again in a few minutes",
    8: "it has no time yet; try again in a minute",
    9: "it could not send right now; try again",
    10: "it has relayed all it may for this key today",
    11: "it has relayed all it may for other owners' keys right now",
    12: "it has relayed all it may to this node today",
}


def mesh_key(secret: bytes, node_key_hex: str) -> bytes:
    return mcc3._hkdf(secret, INFO_MESH, node_key_hex)


def forward_key(secret: bytes, node_key_hex: str) -> bytes:
    return mcc3._hkdf(secret, INFO_FWD, node_key_hex)


def path_bytes(path_len: int, room: int) -> int | None:
    """How many bytes a MeshCore path length stands for (bits 6 and 7: hash size less one, bits 0 to
    5: how many hashes), or None for the reserved size or a path that does not fit `room`."""
    size, count = (path_len >> 6) + 1, path_len & 63
    return None if size == 4 or size * count > room else size * count


def seal_request(
    seed_hex: str, target_key_hex: str, k_mesh: bytes, counter: int, expiry: int, command: str, flags: int = 0
) -> bytes:
    """The 132 bytes a relay puts on the air for the target, signed by the owner's key. ChaCha20
    without a tag: the signature inside guards it."""
    target = keys.node_key(target_key_hex)
    if target is None:
        raise mcc3.SealError("a node is named by its whole public key, 64 hex characters")
    if counter <= 0 or expiry <= 0:
        raise mcc3.SealError("a command carries a counter and an expiry from a set clock, never 0")
    if flags not in (0, FLAG_ZERO_HOP):
        raise mcc3.SealError("a request over the mesh has the flags 0 or 2")
    data = mcc3.command_bytes(command)
    if len(data) > MAX_COMMAND:
        raise mcc3.SealError(f"over the mesh a command is at most {MAX_COMMAND} bytes, this one is {len(data)}")
    sig = eddsa.new(keys.key_from_seed(seed_hex), "rfc8032").sign(
        mcc3.signed_bytes(target, ROAD_MESH, flags, counter, expiry, b"", data)
    )
    cipher = ChaCha20.new(key=k_mesh, nonce=bytes(8) + mcc3._u32(counter))
    cipher.seek(64)  # from block 1, as ChaCha20-Poly1305 does
    sealed = cipher.encrypt(mcc3._u32(expiry) + sig + data + bytes(COMMAND_FIELD - len(data)))
    return bytes([MESH_SUBTYPE, flags]) + mcc3._u32(counter) + sealed


def open_response(k_cmd: bytes, response: bytes) -> dict:
    """The target's answer: `{counter, code, clock, reply}`, or Refused. Up to 15 zeros may follow its
    tag, so each shorter length is tried, and the tag says which one it is."""
    data = bytes(response)
    if len(data) < RESPONSE_MIN or data[0] != mcc3.KIND_RESULT:
        raise mcc3.Refused("bad-fields")
    for _ in range(BLOCK):
        header, body, tag = data[:13], data[13 : -mcc3.TAG_LEN], data[-mcc3.TAG_LEN :]
        try:
            plain = mcc3._aead(k_cmd, header[1:], header).decrypt_and_verify(body, tag)
        except ValueError:
            if data[-1]:
                break
            data = data[:-1]
            continue
        counter, code, clock = struct.unpack_from("<IBI", plain, 0)
        return {"counter": counter, "code": code, "clock": clock, "reply": plain[9:].decode("utf-8", "replace")}
    raise mcc3.Refused("sig-invalid")


def seal_forward(
    k_fwd: bytes,
    relay_key_hex: str,
    counter: int,
    expiry: int,
    rid: bytes,
    target_key_hex: str,
    route: int,
    body: bytes,
    path_len: int = 0,
    path: bytes = b"",
    nonce: bytes | None = None,
) -> str:
    """The base64url payload for `mcc/cmd/<RELAY KEY>`: the relay sends `body` to the target. What a
    relay would answer `bad-body` is refused here. `nonce` is for test vectors only."""
    relay, target = keys.node_key(relay_key_hex), keys.node_key(target_key_hex)
    if relay is None or target is None:
        raise mcc3.SealError("a node is named by its whole public key, 64 hex characters")
    if target == relay:
        raise mcc3.SealError("a relay does not forward to itself")
    if counter <= 0 or expiry <= 0:
        raise mcc3.SealError("a forward carries a counter and an expiry from a set clock, never 0")
    if len(rid) != mcc3.RID_LEN:
        raise mcc3.SealError(f"a reply id is {mcc3.RID_LEN} bytes")
    if route not in (ROUTE_DIRECT, ROUTE_FLOOD):
        raise mcc3.SealError("a route is 0 (direct) or 1 (flood within the relay's home region)")
    if path_bytes(path_len, PATH_ROOM) != len(path):
        raise mcc3.SealError(f"the path does not match its length byte, or is over {PATH_ROOM} bytes")
    if len(body) != BODY or body[0] != MESH_SUBTYPE:
        raise mcc3.SealError(f"a relay forwards a request of {BODY} bytes")
    nonce = secrets.token_bytes(mcc3.NONCE_LEN) if nonce is None else nonce
    header = bytes([KIND_FORWARD, 0]) + nonce
    plain = mcc3._u32(counter) + mcc3._u32(expiry) + rid + bytes.fromhex(target) + bytes([route, path_len])
    plain += path + bytes(PATH_ROOM - len(path)) + bytes([len(body)]) + body
    sealed, tag = mcc3._aead(k_fwd, nonce, header).encrypt_and_digest(plain)
    return keys.b64(header + sealed + tag)


def open_forward_result(k_fwd: bytes, payload) -> dict:
    """`{counter, status, name, clock, sent, snr, path_len, path, response}`, or Refused:
    "sig-invalid" when it does not open under this relay's key. `name` is None for a status not
    known here, `snr` is in quarter-dB or None, `path_len` None when the answer taught no way.
    `response` is for open_response."""
    raw = mcc3._unb64(payload)
    if len(raw) != RESULT_SIZE or raw[0] != KIND_FORWARD_RESULT:
        raise mcc3.Refused("bad-fields")
    header, body, tag = raw[:13], raw[13 : -mcc3.TAG_LEN], raw[-mcc3.TAG_LEN :]
    try:
        plain = mcc3._aead(k_fwd, header[1:], header).decrypt_and_verify(body, tag)
    except ValueError:
        raise mcc3.Refused("sig-invalid") from None
    counter, status, clock, sent, snr, path_len = struct.unpack_from("<IBIBbB", plain, 0)
    used = 0 if path_len == PATH_NONE else path_bytes(path_len, RESULT_PATH_ROOM)
    length = plain[76]
    if used is None or length > MAX_RESPONSE:
        raise mcc3.Refused("bad-fields")
    return {
        "counter": counter,
        "status": status,
        "name": STATUSES[status] if status < len(STATUSES) else None,
        "clock": clock,
        "sent": sent,
        "snr": None if snr == SNR_NONE else snr,
        "path_len": None if path_len == PATH_NONE else path_len,
        "path": plain[12 : 12 + used],
        "response": plain[77 : 77 + length],
    }


def pick(nodes, target, now: float):
    """The owner's node to send through, and the route: `(node, route)`, or None. First the one that
    heard the target itself: it sends straight to it, one transmission. Else the one that caught
    it over hops, else the one heard last, with a flood, since no way there is known. A relay has
    Wi-Fi (the forward reaches it over MQTT), is online, relays, and is on the same command key as the target."""
    relays = [
        node
        for node in nodes
        if node.key != target.key and node.owner == target.owner
        and node.source == ALIVE and node.extra.get("relay") is True
        and node.last_heard is not None and now - node.last_heard.timestamp() < ONLINE_SECS
    ]  # fmt: skip
    if not relays:
        return None
    caught = target.catcher.key if target.catcher is not None else None
    best = max(relays, key=lambda node: (node.key == caught, node.last_heard, node.key))
    return best, ROUTE_DIRECT if best.key == caught and target.catcher.hops == 0 else ROUTE_FLOOD
