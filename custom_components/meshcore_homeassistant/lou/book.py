"""The owner's node book (W-42): one sealed, retained message per command key on `mcc/book/<ID>`.

The format is `planning/mccontrol/w42-book-design-20261130.md` (and, once published, mccontrol-spec's
wire format); the vectors are the `book` section of `mcc3-vectors.json`. In short:

    ID       HKDF-SHA256(command seed, salt empty, "mcc3/bookid/")    topic mcc/book/<ID upper hex>
    K_book   HKDF-SHA256(command seed, salt empty, "mcc3/bookkey/")   ChaCha20-Poly1305 key
    message  'B' 1 nonce(12) ChaCha20-Poly1305[K_book](plain) tag(16), AAD the 14 head bytes then the ID
    plain    counter u64 LE, signature(64), body length u16 LE, body, zeros to 2 + body + pad = 256 k
    signed   "mcc3/book|" ID counter length body, by the command key
    body     raw DEFLATE of canonical JSON

Nothing here connects or sends. Vendored from mccontrol-cli `mccontrol/book.py` (6eecfaf); only the
imports differ (this copy's `mcc3` has no signing helpers, so the two are here), and
`tests/test_book.py` pins it to the `book` vectors of mccontrol-spec 52033ac.
"""

from __future__ import annotations

import json
import re
import secrets
import struct
import zlib

from Crypto.Hash import SHA256
from Crypto.Protocol.KDF import HKDF

from Crypto.Signature import eddsa

from . import keys, mcc3


def _sign(seed_hex, message):
    return eddsa.new(keys.key_from_seed(seed_hex), "rfc8032").sign(message)


def _verify(public_hex, message, signature):
    try:
        key = eddsa.import_public_key(bytes.fromhex(public_hex))
        eddsa.new(key, "rfc8032").verify(message, signature)
        return True
    except ValueError:
        return False


KIND = 0x42                      # "B"
FORMAT = 1
INFO_ID, INFO_KEY = "mcc3/bookid/", "mcc3/bookkey/"
SIG_LABEL = b"mcc3/book|"
TOPIC_PREFIX = f"{mcc3.TOPIC_ROOT}book/"
HEAD = 2 + mcc3.NONCE_LEN        # 14: kind, format, nonce
BLOCK, MAX_BLOCKS = 256, 23
SIZES = tuple(HEAD + 8 + mcc3.SIG_LEN + BLOCK * k + mcc3.TAG_LEN for k in range(1, MAX_BLOCKS + 1))   # 102 + 256 k
MAX_BODY = BLOCK * MAX_BLOCKS - 2
MAX_INFLATED = 1 << 20           # a body that inflates beyond this is refused, not read
VERSION = 1
BY = ("cli", "web", "ha")
PLAIN_FIELDS = ("name", "ver", "meshOnly", "relayChoice")
RELAY_FIELDS = ("relayHears", "relayPaths")
NODE_KEY = re.compile("[0-9A-F]{64}")
MAX_DEPTH = 32                   # lists and objects inside each other; ours needs 6, Python gives up near 1,000
MAX_TIME = 32503680000            # the year 3000, Unix seconds: beyond it a time is a mistake, milliseconds for one


class Refused(mcc3.Refused):
    """A book did not open; `.outcome` names why. A reader drops it silently and changes nothing."""


class TooBig(ValueError):
    """The book does not fit in 23 blocks even after `prune`."""


# -- keys and topic --------------------------------------------------------------------------

def book_ids(seed_hex):
    """`(ID as 64 upper-case hex, K_book)` from the command seed; made again each time, never stored."""
    seed = keys._seed(seed_hex)
    book_id = HKDF(seed, 32, b"", SHA256, context=INFO_ID.encode("ascii"))
    return book_id.hex().upper(), HKDF(seed, 32, b"", SHA256, context=INFO_KEY.encode("ascii"))


def topic(id_hex):
    return TOPIC_PREFIX + id_hex.upper()


# -- the body --------------------------------------------------------------------------------

def _plain_numbers(value):
    """Integral floats as integers, so the canonical text is what JSON.stringify writes too."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: _plain_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain_numbers(v) for v in value]
    return value


def canonical(value):
    """Canonical JSON as UTF-8 bytes: keys sorted, no spaces, integral numbers without '.0'."""
    return json.dumps(_plain_numbers(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def deflate(data):
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    return c.compress(data) + c.flush()


def inflate(data):
    d = zlib.decompressobj(-15)
    try:
        out = d.decompress(data, MAX_INFLATED)
    except zlib.error:
        raise Refused("bad-body") from None
    if not d.eof or d.unconsumed_tail or d.unused_data:
        raise Refused("bad-body")
    return out


def _too_deep(text):
    depth = deepest = 0
    for c in re.sub(r'"[^"\\]*(?:\\.[^"\\]*)*(?:"|\\?\Z)', "", text, flags=re.S):
        depth += (c in "[{") - (c in "]}")
        deepest = max(deepest, depth)
    return deepest > MAX_DEPTH


def _no_constant(name):
    raise ValueError(f"{name} is not JSON")


def body_of(doc):
    return deflate(canonical(doc))


def empty(by="cli", at=0):
    return {"v": VERSION, "at": at, "by": by, "nodes": {}}


# -- sealing ---------------------------------------------------------------------------------

def _signed(book_id, counter, body):
    return SIG_LABEL + book_id + struct.pack("<QH", counter, len(body)) + body


def seal_body(seed_hex, body, counter, nonce=None):
    """The base64url payload for an already deflated body (vectors give it as input, so another
    DEFLATE encoder can still be checked). TooBig when the body needs more than 23 blocks."""
    if len(body) > MAX_BODY:
        raise TooBig(f"the book's body is {len(body)} bytes, at most {MAX_BODY} fit")
    if not 0 <= counter < 1 << 64:
        raise mcc3.SealError("a book counter fits in 64 bits")
    id_hex, key = book_ids(seed_hex)
    book_id = bytes.fromhex(id_hex)
    nonce = secrets.token_bytes(mcc3.NONCE_LEN) if nonce is None else nonce
    sig = _sign(seed_hex, _signed(book_id, counter, body))
    blocks = max(1, -(-(2 + len(body)) // BLOCK))
    tail = struct.pack("<H", len(body)) + body
    plain = struct.pack("<Q", counter) + sig + tail + bytes(BLOCK * blocks - len(tail))
    head = bytes([KIND, FORMAT]) + nonce
    sealed, tag = mcc3._aead(key, nonce, head + book_id).encrypt_and_digest(plain)
    return keys.b64(head + sealed + tag)


def seal_book(seed_hex, doc, counter, nonce=None):
    return seal_body(seed_hex, body_of(doc), counter, nonce)


def open_book(seed_hex, id_hex, payload, last_counter=None):
    """`(counter, doc)` of a book read on `mcc/book/<id_hex>`, or Refused: a wrong kind or format,
    a size not 102 + 256 k, a tag that fails, a bad signature, a body length beyond the plaintext, a
    body that does not inflate or parse, a counter lower than `last_counter`."""
    raw = mcc3._unb64(payload)
    if len(raw) not in SIZES:
        raise Refused("bad-size")
    if raw[0] != KIND or raw[1] != FORMAT:
        raise Refused("bad-kind")
    _, key = book_ids(seed_hex)
    book_id = bytes.fromhex(id_hex)
    head, sealed, tag = raw[:HEAD], raw[HEAD:-mcc3.TAG_LEN], raw[-mcc3.TAG_LEN:]
    try:
        plain = mcc3._aead(key, raw[2:HEAD], head + book_id).decrypt_and_verify(sealed, tag)
    except ValueError:
        raise Refused("tag") from None
    counter = struct.unpack_from("<Q", plain)[0]
    sig = plain[8:8 + mcc3.SIG_LEN]
    length = struct.unpack_from("<H", plain, 8 + mcc3.SIG_LEN)[0]
    start = 8 + mcc3.SIG_LEN + 2
    if start + length > len(plain):
        raise Refused("bad-length")
    body = plain[start:start + length]
    if not _verify(keys.public_key_hex(seed_hex), _signed(book_id, counter, body), sig):
        raise Refused("sig-invalid")
    if last_counter is not None and counter < last_counter:
        raise Refused("old-counter")
    try:
        # Numbers as JavaScript reads them: no NaN, and one with too many digits is infinite.
        text = inflate(body).decode("utf-8")
        if _too_deep(text):
            raise ValueError("too deep")
        doc = json.loads(text, parse_constant=_no_constant,
                         parse_int=lambda digits: int(digits) if len(digits) < 17 else float(digits))
    except (UnicodeDecodeError, ValueError):
        raise Refused("bad-body") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("nodes"), dict):
        raise Refused("bad-body")
    return counter, clean(doc)


# -- merging ---------------------------------------------------------------------------------

def _stamped(item):
    return isinstance(item, list) and len(item) == 2 and isinstance(item[1], (int, float)) \
        and not isinstance(item[1], bool)


def _is_time(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and (value == 0 or 1 <= value < MAX_TIME)


def _alike(value):
    """Whether JavaScript writes it as Python does: no number either would write with an exponent, and
    no `__proto__`, which is not a name like others there."""
    if isinstance(value, dict):
        return "__proto__" not in value and all(map(_alike, value.values()))
    if isinstance(value, list):
        return all(map(_alike, value))
    return isinstance(value, bool) or not isinstance(value, (int, float)) or value == 0 or 1e-4 <= abs(value) < 1e15


def _writable(name, value):
    """Whether canonical JSON can say it, and the same in every program: no infinite number, no half of
    a character pair, not in the name either."""
    try:
        canonical({name: value})
    except (ValueError, OverflowError):
        return False
    return _alike({name: value})


def clean(doc):
    """The book without what no program writes: a node whose key is not 64 upper-case hex or whose
    `added` or `removed` is neither a time nor null (never), a field without a time of its own, and a
    value JSON cannot say. One such entry must not stop the rest of the list; what this program knows
    of the node stays. Times are Unix seconds. The web tool's clean() must give the same."""
    def usable(name, item):
        if name in PLAIN_FIELDS:
            return _stamped(item) and _is_time(item[1]) and _writable(name, item)
        if name in RELAY_FIELDS:
            return isinstance(item, dict)
        return item is not None and _writable(name, item)             # a newer program's own: left alone
    out = {k: v for k, v in doc.items() if k != "nodes" and (_is_time(v) if k == "at" else _writable(k, v))}
    out["nodes"] = {}
    for key, entry in doc["nodes"].items():
        if not NODE_KEY.fullmatch(key) or not isinstance(entry, dict) \
                or not all(entry.get(k) is None or _is_time(entry[k]) for k in ("added", "removed")):
            continue
        fields = entry.get("f")
        entry = {k: v for k, v in entry.items() if k != "f" and _writable(k, v)}
        if isinstance(fields, dict):
            entry["f"] = {n: {r: v for r, v in item.items() if _stamped(v) and _is_time(v[1]) and _writable(r, v)}
                          if n in RELAY_FIELDS else item for n, item in fields.items() if usable(n, item)}
        out["nodes"][key] = entry
    return out


def _newer(a, b):
    """The larger t wins; on an equal t the larger canonical JSON of the value."""
    if not (_stamped(a) and _stamped(b)):
        return _larger(a, b)
    return a if (a[1], canonical(a[0])) >= (b[1], canonical(b[0])) else b


def _larger(a, b):
    """Two values with no rule of their own: the larger canonical JSON, so the merge stays commutative."""
    return a if canonical(a) >= canonical(b) else b


def _max_time(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


def _merge_field(name, a, b):
    if isinstance(a, dict) and isinstance(b, dict):            # kept per relay
        return {k: _newer(a[k], b[k]) if k in a and k in b else (a.get(k) if k in a else b[k])
                for k in sorted(set(a) | set(b))}
    return _newer(a, b)


def _merge_node(a, b):
    out = {}
    for k in sorted(set(a) | set(b)):
        if k not in a or k not in b:
            out[k] = a[k] if k in a else b[k]
        elif k in ("added", "removed"):
            out[k] = _max_time(a[k], b[k])
        elif k == "f" and isinstance(a[k], dict) and isinstance(b[k], dict):
            fa, fb = a[k], b[k]
            out[k] = {n: _merge_field(n, fa[n], fb[n]) if n in fa and n in fb else (fa[n] if n in fa else fb[n])
                      for n in sorted(set(fa) | set(fb))}
        else:
            out[k] = _larger(a[k], b[k])
    return out


def merge(a, b):
    """Commutative and idempotent. `at` and `by` come with the newer of the two and take no part."""
    a, b = a or empty(), b or empty()
    first, second = (a, b) if (a.get("at") or 0, canonical(a.get("by"))) >= (b.get("at") or 0, canonical(b.get("by"))) \
        else (b, a)
    out = {}
    for k in sorted(set(a) | set(b)):
        if k in ("at", "by"):
            out[k] = first.get(k, second.get(k))
        elif k not in a or k not in b:
            out[k] = a[k] if k in a else b[k]
        elif k == "nodes":
            na, nb = a[k], b[k]
            out[k] = {key: _merge_node(na[key], nb[key]) if key in na and key in nb else (na[key] if key in na else nb[key])
                      for key in sorted(set(na) | set(nb))}
        else:
            out[k] = _larger(a[k], b[k])
    return out


def listed(entry):
    """A node is listed when it was never removed, or added again after its removal."""
    removed = entry.get("removed")
    added = entry.get("added")
    return removed is None or (added is not None and added > removed)


def same(a, b):
    """Equal books, ignoring `at` and `by`."""
    strip = lambda d: {k: v for k, v in (d or empty()).items() if k not in ("at", "by")}
    return canonical(strip(a)) == canonical(strip(b))


# -- size ------------------------------------------------------------------------------------

def fits(doc):
    return len(body_of(doc)) <= MAX_BODY


def differs(mine, server):
    """Whether the server's book should be replaced by `mine`, which has been merged with it. A book that
    has to be cut to size differs only in the nodes listed: each program cuts the removed ones at another
    place, since their DEFLATE differs, and would write them back and forth."""
    mine = {**mine, "at": server.get("at"), "by": server.get("by")}
    if not fits(mine):
        mine, server = ({**d, "nodes": {k: e for k, e in d["nodes"].items() if listed(e)}} for d in (mine, server))
    return not same(mine, server)


def prune(doc, server=None):
    """A copy that fits: first without the fields of removed nodes, then without the oldest removal
    entries. A removal of a node that `server` still lists goes last: without it the program that lists
    the node would write it back for ever, and at least one such removal must get through. TooBig when
    the listed nodes leave no room; the caller then writes nothing and says so."""
    if fits(doc):
        return doc
    out = json.loads(canonical(doc))
    gone = [key for key, entry in out["nodes"].items() if not listed(entry)]
    for key in gone:
        out["nodes"][key].pop("f", None)
    if fits(out):
        return out
    unheard = {key for key, entry in server["nodes"].items() if listed(entry)} if server else set()
    order = sorted(gone, key=lambda k: (k in unheard, out["nodes"][k].get("removed") or 0, k))
    for key in order[:-1] if order and order[-1] in unheard else order:
        del out["nodes"][key]
        if fits(out):
            return out
    raise TooBig("the book is too big even without the removed nodes")
