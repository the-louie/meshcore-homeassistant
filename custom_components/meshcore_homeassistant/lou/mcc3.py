"""Opening what a lou node seals to its owner (the alive message and the announce in the
shared node store, mccontrol-spec `docs/protocol.md` 12.1 to 12.8), and sealing a command to
one node with its sealed result (`docs/wire-format-mcc3.md`).

From mccontrol-cli `mccontrol/mcc3.py` (derive, open_alive, malive_key, owner_tag,
open_announce, announce_is_for, announce_signature_ok, open_node_entry, node_entry_key,
node_from_topic, seal_command, open_result) and `mccontrol/plane.py` (open_alive, open_node, newer).

    S        X25519(owner command key, node identity)
    K_alive  HKDF-SHA256(S, salt empty, "mcc3/alive/"  + KEY)   alive messages
    K_malive HKDF-SHA256(S, salt empty, "mcc3/malive/" + KEY)   announces
    K_cmd    HKDF-SHA256(S, salt empty, "mcc3/cmd/"    + KEY)   commands and their results
    signed   "mcc3/sig|" node key, road, flags, counter, expiry, RID, command   by the owner's key
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import struct

from Crypto.Cipher import ChaCha20_Poly1305
from Crypto.Hash import SHA256
from Crypto.Protocol.KDF import HKDF
from Crypto.Signature import eddsa

from . import keys

TOPIC_ROOT = "mcc/"
ALIVE_FILTER = f"{TOPIC_ROOT}alive/+"
NODE_FILTER = f"{TOPIC_ROOT}node/+"

INFO_ALIVE = "mcc3/alive/"
INFO_MALIVE = "mcc3/malive/"
INFO_CMD = "mcc3/cmd/"
SIG_LABEL = b"mcc3/sig|"
OWN_LABEL = b"mcc3/own|"
ANN_LABEL = b"mcc3/ann|"

KIND_ALIVE, KIND_ANNOUNCE, KIND_NODE = 0x41, 0x4D, 0x4E  # "A", "M", "N"
KIND_COMMAND, KIND_RESULT = 0x43, 0x52  # "C", "R"
NONCE_LEN, TAG_LEN, SIG_LEN, RID_LEN = 12, 16, 64, 16
ROAD_MQTT = 0x00
COMMAND_PADS, RESULT_PADS = (64, 160), (256, 512)
MAX_COMMAND = 160
COMMAND_SIZES = tuple(2 + NONCE_LEN + 4 + 4 + RID_LEN + SIG_LEN + p + TAG_LEN for p in COMMAND_PADS)  # 182, 278
RESULT_SIZES = tuple(1 + NONCE_LEN + p + TAG_LEN for p in RESULT_PADS)  # 285, 541
ALIVE_PLAIN = 160
ALIVE_SIZE = 1 + NONCE_LEN + ALIVE_PLAIN + TAG_LEN  # 189
ALIVE_FLAG_CLOCK = 0x08
ALIVE_FLAG_RELAY = 0x10
# The battery (lou-21, byte 31): 2500 + 20 x b mV, 0 no reading (and every node before lou-21).
ALIVE_BATTERY_BASE_MV, ALIVE_BATTERY_STEP_MV = 2500, 20
ALIVE_FIELDS = ("boot", "sequence", "uptime", "clock", "last_counter", "interval")

ANNOUNCE_SIZE, ANNOUNCE_SEALED, ANNOUNCE_TAG = 101, 47, 8
ANNOUNCE_SIGNED_SIZE = ANNOUNCE_SIZE + SIG_LEN  # 165
ANNOUNCE_MAX_VERSION, ANNOUNCE_MAX_NAME = 14, 16
NODE_CATCHER_SIZE = 40
NODE_HEAD = ANNOUNCE_SIGNED_SIZE + 1  # kind, announce bytes 1..164, count
VIA_ZERO_HOP, VIA_DIRECT, VIA_FLOOD = 0, 1, 2


class SealError(ValueError):
    """A command could not be sealed. Never carries a key."""


class Refused(ValueError):
    """A message did not open. `.outcome` is the firmware's name for why."""

    def __init__(self, outcome: str) -> None:
        super().__init__(outcome)
        self.outcome = outcome


def _u32(value: int) -> bytes:
    return struct.pack("<I", value)


def _aead(key: bytes, nonce: bytes, aad: bytes):
    cipher = ChaCha20_Poly1305.new(key=key, nonce=nonce)
    cipher.update(aad)
    return cipher


def _unb64(payload) -> bytes:
    try:
        return keys.unb64(payload)
    except ValueError:
        raise Refused("bad-fields") from None


def _hkdf(secret: bytes, info: str, node_key_hex: str) -> bytes:
    node = keys.node_key(node_key_hex)
    if node is None:
        raise Refused("bad-fields")
    return HKDF(secret, 32, b"", SHA256, context=(info + node).encode("ascii"))


def alive_key(secret: bytes, node_key_hex: str) -> bytes:
    return _hkdf(secret, INFO_ALIVE, node_key_hex)


def malive_key(secret: bytes, node_key_hex: str) -> bytes:
    return _hkdf(secret, INFO_MALIVE, node_key_hex)


def cmd_key(secret: bytes, node_key_hex: str) -> bytes:
    return _hkdf(secret, INFO_CMD, node_key_hex)


# -- topics ----------------------------------------------------------------------------------


def _topic_key(topic: str, kind: str) -> str | None:
    parts = (topic or "").split("/")
    if len(parts) != 3 or parts[0] + "/" != TOPIC_ROOT or parts[1] != kind:
        return None
    if parts[2] != parts[2].upper():
        return None
    return keys.node_key(parts[2])


def command_topic(node_key_hex: str) -> str:
    key = keys.node_key(node_key_hex)
    if key is None:
        raise SealError("a node is named by its whole public key, 64 hex characters")
    return f"{TOPIC_ROOT}cmd/{key}"


def new_rid() -> bytes:
    """A reply id: 16 random bytes, once per broker session."""
    return secrets.token_bytes(RID_LEN)


def reply_topic(rid: bytes) -> str:
    if len(rid) != RID_LEN:
        raise SealError(f"a reply id is {RID_LEN} bytes")
    return f"{TOPIC_ROOT}r/{rid.hex().upper()}"


def alive_topic_key(topic: str) -> str | None:
    """The node KEY of `mcc/alive/<KEY>`, else None."""
    return _topic_key(topic, "alive")


def node_entry_key(topic: str) -> str | None:
    """The node KEY of `mcc/node/<KEY>`, else None."""
    return _topic_key(topic, "node")


# -- alive (mcc/alive/<KEY>, retained) -------------------------------------------------------


def open_alive_fields(key: bytes, payload) -> dict:
    """The fields of an alive message that opens under K_alive `key`, or Refused."""
    raw = _unb64(payload)
    if len(raw) != ALIVE_SIZE or raw[0] != KIND_ALIVE:
        raise Refused("bad-fields")
    header, body, tag = raw[:13], raw[13:-TAG_LEN], raw[-TAG_LEN:]
    try:
        p = _aead(key, header[1:], header).decrypt_and_verify(body, tag)
    except ValueError:
        raise Refused("sig-invalid") from None
    out = dict(zip(ALIVE_FIELDS, struct.unpack_from("<IIIIII", p, 0)))
    out.update(
        flags=p[24],
        mesh=p[25],
        fingerprint=p[26:30].hex().upper(),
        via=p[30],
        battery_mv=None if p[31] == 0 else ALIVE_BATTERY_BASE_MV + ALIVE_BATTERY_STEP_MV * p[31],
        relay=bool(p[24] & ALIVE_FLAG_RELAY),
    )
    at = 32
    for name in ("version", "region", "name"):
        n = p[at]
        if at + 1 + n > ALIVE_PLAIN:
            raise Refused("bad-fields")
        out[name] = p[at + 1 : at + 1 + n].decode("utf-8", "replace")
        at += 1 + n
    return out


# -- a command (mcc/cmd/<KEY>) and its result (mcc/r/<RID>) ---------------------------------


def command_bytes(command: str) -> bytes:
    """The command as UTF-8 under the envelope's rule (printable, no '|', 1..160 bytes), or
    SealError."""
    if not isinstance(command, str) or not command or not command.isprintable():
        raise SealError("a command is printable text")
    if "|" in command:
        raise SealError("a command may not contain '|'")
    try:
        data = command.encode("utf-8")
    except UnicodeEncodeError:
        raise SealError("a command is printable text") from None
    if len(data) > MAX_COMMAND:
        raise SealError(f"a command is 1..{MAX_COMMAND} bytes, this one is {len(data)}")
    return data


def signed_bytes(node_key_hex: str, road: int, flags: int, counter: int, expiry: int, rid: bytes, data: bytes) -> bytes:
    """What the command key signs: the node key and the road are inside, so a command cannot
    be replayed at another node or moved between MQTT and the mesh."""
    return SIG_LABEL + bytes.fromhex(node_key_hex) + bytes([road, flags]) + _u32(counter) + _u32(expiry) + rid + data


def _pad(data: bytes, sizes: tuple[int, ...]) -> bytes:
    for size in sizes:
        if len(data) <= size:
            return data + bytes(size - len(data))
    raise SealError("too long")


def seal_command(
    seed_hex: str,
    node_key_hex: str,
    k_cmd: bytes,
    counter: int,
    expiry: int,
    rid: bytes,
    command: str,
    nonce: bytes | None = None,
) -> str:
    """The base64url payload for `mcc/cmd/<KEY>`, signed by the owner's key and sealed under
    K_cmd. `nonce` is for test vectors only.

    The node runs a plane command with its own clock as the console's sender timestamp, never
    0 (the firmware's `mqttCtrlSenderStamp`): nothing in this envelope can ask for the
    privilege of 0. A zero counter or expiry, which only a clock at 1970 would give, is
    refused here all the same."""
    node = keys.node_key(node_key_hex)
    if node is None:
        raise SealError("a node is named by its whole public key, 64 hex characters")
    if counter <= 0 or expiry <= 0:
        raise SealError("a command carries a counter and an expiry from a set clock, never 0")
    if len(rid) != RID_LEN:
        raise SealError(f"a reply id is {RID_LEN} bytes")
    data = command_bytes(command)
    sig = eddsa.new(keys.key_from_seed(seed_hex), "rfc8032").sign(
        signed_bytes(node, ROAD_MQTT, 0, counter, expiry, rid, data)
    )
    nonce = secrets.token_bytes(NONCE_LEN) if nonce is None else nonce
    header = bytes([KIND_COMMAND, 0]) + nonce
    plain = _u32(counter) + _u32(expiry) + rid + sig + _pad(data, COMMAND_PADS)
    body, tag = _aead(k_cmd, nonce, header).encrypt_and_digest(plain)
    return keys.b64(header + body + tag)


def open_result(k_cmd: bytes, payload) -> dict:
    """`{counter, code, clock, command, reply}`, or Refused: "bad-fields", or "sig-invalid" when
    it does not open under this K_cmd (another node's answer on the RID, or altered)."""
    raw = _unb64(payload)
    if len(raw) not in RESULT_SIZES or raw[0] != KIND_RESULT:
        raise Refused("bad-fields")
    header, body, tag = raw[:13], raw[13:-TAG_LEN], raw[-TAG_LEN:]
    try:
        plain = _aead(k_cmd, header[1:], header).decrypt_and_verify(body, tag)
    except ValueError:
        raise Refused("sig-invalid") from None
    counter, code, clock, n = struct.unpack_from("<IBIB", plain, 0)
    if n > MAX_COMMAND:
        raise Refused("bad-fields")
    return {
        "counter": counter,
        "code": code,
        "clock": clock,
        "command": plain[10 : 10 + n].decode("utf-8", "replace"),
        "reply": plain[10 + n :].rstrip(b"\0").decode("utf-8", "replace"),
    }


# -- the announce and the shared node store (lou-21) ----------------------------------------


def owner_tag(command_key_hex: str, node_key_hex: str, boot: int, sequence: int) -> bytes:
    """The four bytes that say an announce is for this command key."""
    return hashlib.sha256(
        OWN_LABEL
        + bytes.fromhex(command_key_hex)
        + bytes.fromhex(node_key_hex)
        + _u32(boot)
        + _u32(sequence)
    ).digest()[:4]


def _announce_nonce(boot: int, sequence: int) -> bytes:
    return bytes(4) + _u32(boot) + _u32(sequence)


def is_announce(raw: bytes) -> bool:
    return len(raw) == ANNOUNCE_SIGNED_SIZE and raw[33] == KIND_ANNOUNCE


def announce_is_for(command_key_hex: str, raw: bytes) -> bool:
    """Is the announce's owner tag this command key's? One SHA-256, no X25519."""
    raw = bytes(raw)
    if not is_announce(raw):
        return False
    boot, sequence = struct.unpack_from("<II", raw, 38)
    return hmac.compare_digest(raw[34:38], owner_tag(command_key_hex, raw[1:33].hex(), boot, sequence))


def announce_signature_ok(raw: bytes) -> bool:
    """The node's own Ed25519 signature over "mcc3/ann|" and bytes 1..100."""
    raw = bytes(raw)
    if not is_announce(raw):
        return False
    try:
        key = eddsa.import_public_key(raw[1:33])
        eddsa.new(key, "rfc8032").verify(ANN_LABEL + raw[1:ANNOUNCE_SIZE], raw[ANNOUNCE_SIZE:])
        return True
    except ValueError:
        return False


def open_announce(key: bytes, command_key_hex: str, payload: bytes) -> dict:
    """The fields of an announce (`node_key` too), or Refused: `not-announce`, `other-owner`,
    `does-not-open` (the 8-byte tag is made again here and compared), `bad-fields`."""
    raw = bytes(payload)
    if len(raw) not in (ANNOUNCE_SIZE, ANNOUNCE_SIGNED_SIZE) or raw[33] != KIND_ANNOUNCE:
        raise Refused("not-announce")
    node = raw[1:33].hex().upper()
    boot, sequence = struct.unpack_from("<II", raw, 38)
    if not hmac.compare_digest(raw[34:38], owner_tag(command_key_hex, node, boot, sequence)):
        raise Refused("other-owner")
    nonce, aad, body = _announce_nonce(boot, sequence), raw[1:46], raw[46 : 46 + ANNOUNCE_SEALED]
    p = _aead(key, nonce, aad).decrypt(body)
    _again, tag = _aead(key, nonce, aad).encrypt_and_digest(p)
    if not hmac.compare_digest(tag[:ANNOUNCE_TAG], raw[46 + ANNOUNCE_SEALED : ANNOUNCE_SIZE]):
        raise Refused("does-not-open")
    out = {"node_key": node, "boot": boot, "sequence": sequence}
    out.update(
        zip(("uptime", "clock", "last_counter", "flags", "battery_mv"), struct.unpack_from("<IIIBH", p, 0))
    )
    at = 15
    for name, limit in (("version", ANNOUNCE_MAX_VERSION), ("name", ANNOUNCE_MAX_NAME)):
        n = p[at]
        if n > limit or at + 1 + n > ANNOUNCE_SEALED:
            raise Refused("bad-fields")
        out[name] = p[at + 1 : at + 1 + n].decode("utf-8", "replace")
        at += 1 + n
    return out


def open_signed_announce(key: bytes, command_key_hex: str, payload: bytes) -> dict:
    """A signed announce in the spec's order: size and kind, owner tag, signature, seal."""
    raw = bytes(payload)
    if not is_announce(raw):
        raise Refused("not-announce")
    if not announce_is_for(command_key_hex, raw):
        raise Refused("other-owner")
    if not announce_signature_ok(raw):
        raise Refused("bad-signature")
    return open_announce(key, command_key_hex, raw)


def open_node_entry(payload) -> dict:
    """What a store entry says, unchecked: `{node_key, boot, sequence, announce (165 bytes,
    byte 0 rebuilt), report, catchers}`, or Refused("bad-fields")."""
    raw = _unb64(payload)
    if len(raw) < NODE_HEAD or raw[0] != KIND_NODE:
        raise Refused("bad-fields")
    count = raw[NODE_HEAD - 1]
    if len(raw) != NODE_HEAD + count * NODE_CATCHER_SIZE:
        raise Refused("bad-fields")
    announce = raw[1:2] + raw[1:ANNOUNCE_SIGNED_SIZE]
    if not is_announce(announce):
        raise Refused("bad-fields")
    catchers = []
    for i in range(count):
        at = NODE_HEAD + i * NODE_CATCHER_SIZE
        arrival, snr, hops, via, lst = struct.unpack_from("<IbBBB", raw, at + 32)
        catchers.append(
            {"key": raw[at : at + 32].hex().upper(), "arrival": arrival, "snr": snr, "hops": hops, "via": via, "list": lst}
        )
    boot, sequence = struct.unpack_from("<II", announce, 38)
    return {
        "node_key": announce[1:33].hex().upper(),
        "boot": boot,
        "sequence": sequence,
        "announce": announce,
        "report": announce[ANNOUNCE_SIZE : ANNOUNCE_SIZE + 4].hex().upper(),
        "catchers": catchers,
    }


# -- the owner's side, with a cache of S per node key (plane.py) -----------------------------


class Opener:
    """Opens alive messages and store entries with one owner's command seed. `cache` maps a
    node KEY to S, computed once (~ms of X25519) and reused (~10 us an open after)."""

    def __init__(self, seed_hex: str) -> None:
        self._seed = seed_hex
        self.public_key = keys.public_key_hex(seed_hex)
        self.cache: dict[str, bytes] = {}

    def _secret(self, key: str) -> bytes:
        secret = self.cache.get(key)
        if secret is None:
            secret = self.cache[key] = keys.shared_secret(self._seed, key)
        return secret

    @property
    def seed(self) -> str:
        """The seed, for the config entry only: never logged or shown."""
        return self._seed

    def cmd_key(self, key: str) -> bytes:
        """K_cmd for one node: what seals a command to it and opens its result."""
        return cmd_key(self._secret(key), key)

    def seal_command(self, key: str, counter: int, expiry: int, rid: bytes, command: str) -> str:
        """A command to node `key`, signed by this key and sealed under its K_cmd."""
        return seal_command(self._seed, key, self.cmd_key(key), counter, expiry, rid, command)

    def forward_key(self, key: str) -> bytes:
        """K_fwd for one relay: what seals a forward to it and opens its result."""
        return relay.forward_key(self._secret(key), key)

    def seal_request(self, key: str, counter: int, expiry: int, command: str, flags: int) -> bytes:
        """A command to node `key` as a relay sends it over the mesh, signed by this key."""
        return relay.seal_request(self._seed, key, relay.mesh_key(self._secret(key), key), counter, expiry, command, flags)

    def alive(self, key: str, payload) -> tuple[str, dict | None]:
        """`("ours", fields)`, `("empty", None)` for the will, `("foreign", None)` otherwise."""
        if not payload:
            return "empty", None
        try:
            return "ours", open_alive_fields(alive_key(self._secret(key), key), payload)
        except Refused:
            return "foreign", None

    def node(self, topic_key: str, payload) -> dict | None:
        """One store entry, checked in the spec's order (owner tag, signature, seal): the
        announce's fields with `report` and `catchers`, or None when it is not ours or not valid."""
        try:
            entry = open_node_entry(payload)
        except Refused:
            return None
        if entry["node_key"] != topic_key:
            return None
        if not announce_is_for(self.public_key, entry["announce"]):
            return None
        if not announce_signature_ok(entry["announce"]):
            return None
        node = entry["node_key"]
        try:
            fields = open_announce(malive_key(self._secret(node), node), self.public_key, entry["announce"])
        except Refused:
            return None
        return dict(fields, report=entry["report"], catchers=entry["catchers"])


def newer(fields: dict, than: dict | None) -> bool:
    """A higher (boot, sequence) replaces a lower one; a lower one is a stale copy."""
    if not than:
        return True
    return (fields["boot"], fields["sequence"]) > (than.get("boot", -1), than.get("sequence", -1))


from . import relay  # noqa: E402  relay builds on this module, so it comes last
