"""The vendored opening code against mccontrol-spec's vectors (tests/vectors, a copy of the spec's
v0.6.1 files, pinned by MANIFEST.sha256), the way mccontrol-cli pins its own copy."""

from __future__ import annotations

import copy
import hashlib
import json
import pathlib

import pytest

from custom_components.meshcore_homeassistant.lou import keyfile, keys, mcc3, token

from .sealing import seal_alive, seal_announce, seal_node_entry, sign_announce

VECTORS = pathlib.Path(__file__).parent / "vectors"
KB = json.loads((VECTORS / "key-backup-vectors.json").read_text(encoding="utf-8"))
M3 = json.loads((VECTORS / "mcc3-vectors.json").read_text(encoding="utf-8"))
MA = json.loads((VECTORS / "malive-vectors.json").read_text(encoding="utf-8"))

OWNER_SEED = MA["keys"]["seeds"]["owner"]
OWNER = MA["keys"]["public"]["owner"]
SEEDS = MA["keys"]["seeds"]
PUBLIC = MA["keys"]["public"]
K_MALIVE = bytes.fromhex(MA["keys"]["k_malive_node"])


def test_the_vectors_are_the_specs_unchanged():
    lines = (VECTORS / "MANIFEST.sha256").read_text().split("\n")
    pinned = dict(reversed(line.split()) for line in lines if line.strip())
    assert set(pinned) == {"key-backup-vectors.json", "malive-vectors.json", "mcc3-vectors.json"}
    for name, digest in pinned.items():
        assert hashlib.sha256((VECTORS / name).read_bytes()).hexdigest() == digest, name
    assert (VECTORS / "SOURCE").read_text().startswith("sweden-mesh/mccontrol-spec v0.6.1")


# -- the key backup file ---------------------------------------------------------------------


def test_backup_opens_with_the_right_passphrase():
    assert keyfile.read(json.dumps(KB["sealed"]), KB["passphrase"]) == KB["seed"]


def test_passphrase_is_nfc_normalised():
    import unicodedata

    nfd = unicodedata.normalize("NFD", KB["passphrase"])
    assert nfd != KB["passphrase"]
    assert keyfile.read(json.dumps(KB["sealed"]), nfd) == KB["seed"]


@pytest.mark.parametrize("passphrase", ["fel lösenord", "", None, KB["passphrase"] + " "])
def test_backup_refuses_a_wrong_passphrase(passphrase):
    with pytest.raises(keyfile.KeyFileError) as exc:
        keyfile.read(json.dumps(KB["sealed"]), passphrase)
    assert exc.value.reason == "wrong_passphrase"
    assert KB["seed"] not in str(exc.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (("kdf", "iterations"), 1001),
        (("kdf", "salt"), "00" * 16),
        (("cipher", "nonce"), "00" * 12),
        (("public_key",), "00" * 32),
    ],
)
def test_a_changed_header_fails_like_a_wrong_passphrase(field, value):
    data = copy.deepcopy(KB["sealed"])
    target = data
    for name in field[:-1]:
        target = target[name]
    target[field[-1]] = value
    with pytest.raises(keyfile.KeyFileError) as exc:
        keyfile.read(json.dumps(data), KB["passphrase"])
    assert exc.value.reason == "wrong_passphrase"


def test_the_created_field_is_not_bound():
    data = dict(KB["sealed"], created="2030-01-01T00:00:00+00:00")
    assert keyfile.read(json.dumps(data), KB["passphrase"]) == KB["seed"]


@pytest.mark.parametrize("text", [KB["seed"], KB["seed"].upper(), f"  {KB['seed']}\n"])
def test_a_hex_file_needs_no_passphrase(text):
    assert keyfile.read(text) == KB["seed"]


@pytest.mark.parametrize(
    "text",
    ["", "hello", KB["seed"][:-2], KB["seed"] + "00", "{not json", '{"format": "something else"}',
     json.dumps(dict(KB["sealed"], version=2)), json.dumps(dict(KB["sealed"], ciphertext="00"))],
)
def test_not_a_key(text):
    with pytest.raises(keyfile.KeyFileError) as exc:
        keyfile.read(text, KB["passphrase"])
    assert exc.value.reason == "not_a_key"


def test_the_backup_names_its_public_key():
    assert keys.public_key_hex(KB["seed"]) == KB["sealed"]["public_key"]


# -- keys and the alive message ---------------------------------------------------------------


def test_shared_secret_and_k_alive():
    k = M3["keys"]
    s = keys.shared_secret(k["seeds"]["command"], k["public"]["node"])
    assert s.hex().upper() == k["shared_secret"]
    assert mcc3.alive_key(s, k["public"]["node"]).hex().upper() == k["owner"]["alive"]
    assert keys.public_key_hex(k["seeds"]["command"]) == k["public"]["command"]


@pytest.mark.parametrize("v", M3["alive"], ids=lambda v: v["name"])
def test_alive_vectors_open(v):
    k = M3["keys"]
    key = bytes.fromhex(k["owner"]["alive"])
    assert mcc3.open_alive_fields(key, v["payload"]) == v["opened"]
    assert mcc3.alive_topic_key(v["topic"]) == k["public"]["node"]
    opener = mcc3.Opener(k["seeds"]["command"])
    assert opener.alive(k["public"]["node"], v["payload"]) == ("ours", v["opened"])
    # the test helper seals exactly what the node does
    assert seal_alive(key, v["fields"], bytes.fromhex(v["nonce"])) == v["payload"]


@pytest.mark.parametrize("v", M3["alive"][:1], ids=lambda v: v["name"])
def test_alive_of_another_owner_or_node_does_not_open(v):
    k = M3["keys"]
    other = mcc3.Opener(k["seeds"]["other_owner"])
    assert other.alive(k["public"]["node"], v["payload"]) == ("foreign", None)
    mine = mcc3.Opener(k["seeds"]["command"])
    assert mine.alive(k["public"]["other_node"], v["payload"]) == ("foreign", None)
    assert mine.alive(k["public"]["node"], b"") == ("empty", None)


@pytest.mark.parametrize(
    "r", [r for r in M3["refusals"] if r.get("kind") == "alive"], ids=lambda r: r["name"]
)
def test_alive_refusals(r):
    key = bytes.fromhex(r["keys"]["alive"])
    with pytest.raises(mcc3.Refused) as exc:
        mcc3.open_alive_fields(key, r["input"])
    assert exc.value.outcome == r["outcome"]


# -- the announce and the store ---------------------------------------------------------------


def test_k_malive():
    s = keys.shared_secret(OWNER_SEED, PUBLIC["node"])
    assert s.hex().upper() == MA["keys"]["shared_node_owner"]
    assert mcc3.malive_key(s, PUBLIC["node"]).hex().upper() == MA["keys"]["k_malive_node"]


@pytest.mark.parametrize("a", MA["announces"], ids=lambda a: a["name"])
def test_announce_vectors_open(a):
    raw = bytes.fromhex(a["payload"])
    node = PUBLIC[a["node"]]
    key = mcc3.malive_key(keys.shared_secret(OWNER_SEED, node), node)
    assert mcc3.owner_tag(OWNER, node, a["fields"]["boot"], a["fields"]["sequence"]).hex().upper() == a["owner_tag"]
    opened = mcc3.open_signed_announce(key, OWNER, raw)
    assert opened == dict(a["opened"], node_key=node)
    body = seal_announce(key, OWNER, node, a["fields"])
    assert sign_announce(SEEDS[a["node"]], body) == raw


@pytest.mark.parametrize("r", MA["refusals"], ids=lambda r: r["name"])
def test_announce_refusals(r):
    """The vectors give the Observer's word, which checks the signature first; a tool checks
    the owner tag first, so a changed boot counter or node key is other-owner here."""
    raw = bytes.fromhex(r["input"])
    with pytest.raises(mcc3.Refused) as said:
        mcc3.open_signed_announce(K_MALIVE, OWNER, raw)
    tag_first = r["outcome"] == "bad-signature" and not mcc3.announce_is_for(OWNER, raw)
    assert said.value.outcome == ("other-owner" if tag_first else r["outcome"])
    if r["outcome"] == "bad-signature":
        assert not mcc3.announce_signature_ok(raw)


@pytest.mark.parametrize("s", MA["seen"], ids=lambda s: s["name"])
def test_a_store_entry_from_an_observers_seen_forward_opens(s):
    raw = keys.unb64(s["payload"])
    announce = raw[1:2] + raw[1 : mcc3.ANNOUNCE_SIGNED_SIZE]
    catcher = {"key": PUBLIC["catcher"], "arrival": 1795000000, "snr": raw[165] - 256 if raw[165] > 127 else raw[165],
               "hops": raw[166], "via": raw[167], "list": 0}
    payload = seal_node_entry(announce, [catcher])
    opened = mcc3.Opener(OWNER_SEED).node(s["opened"]["node_key"], payload)
    assert opened is not None
    assert opened["catchers"] == [catcher]
    assert opened["report"] == announce[101:105].hex().upper()


def test_a_store_entry_under_another_topic_is_not_shown():
    a = MA["announces"][0]
    payload = seal_node_entry(bytes.fromhex(a["payload"]))
    assert mcc3.Opener(OWNER_SEED).node(PUBLIC["node"], payload)["name"] == a["opened"]["name"]
    assert mcc3.Opener(OWNER_SEED).node(PUBLIC["catcher"], payload) is None
    assert mcc3.Opener(SEEDS["other_owner"]).node(PUBLIC["node"], payload) is None


@pytest.mark.parametrize("r", MA["refusals"], ids=lambda r: r["name"])
def test_no_refused_announce_shows_from_the_store(r):
    raw = bytes.fromhex(r["input"])
    if len(raw) != mcc3.ANNOUNCE_SIGNED_SIZE:
        return  # not storable at all
    payload = seal_node_entry(raw)
    assert mcc3.Opener(OWNER_SEED).node(raw[1:33].hex().upper(), payload) is None


@pytest.mark.parametrize("payload", ["", "!!", keys.b64(b"N" + bytes(200)), keys.b64(bytes([0x4E]) + bytes(165))])
def test_malformed_store_entries(payload):
    assert mcc3.Opener(OWNER_SEED).node(PUBLIC["node"], payload) is None


def test_topics():
    node = PUBLIC["node"]
    assert mcc3.node_entry_key(f"mcc/node/{node}") == node
    assert mcc3.node_entry_key(f"mcc/node/{node.lower()}") is None
    assert mcc3.node_entry_key(f"mcc/alive/{node}") is None
    assert mcc3.alive_topic_key(f"mcc/alive/{node}") == node
    assert mcc3.alive_topic_key(f"mcc/alive/{node[:8]}") is None
    assert mcc3.alive_topic_key(f"mcc/cmd/{node}") is None


def test_login_token_names_a_throwaway_key():
    seed = token.new_login_seed()
    assert seed != token.new_login_seed()
    t = token.make(seed, "mqtt-meshcore.louie.se", now=1795000000)
    header, payload, sig = t.split(".")
    import base64

    body = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert body["publicKey"] == keys.public_key_hex(seed)
    assert body["aud"] == "mqtt-meshcore.louie.se" and body["exp"] - body["iat"] == 86400
    assert len(sig) == 128 and sig == sig.upper()
    assert token.username(seed) == "v1_" + keys.public_key_hex(seed)
    from Crypto.Signature import eddsa

    eddsa.new(eddsa.import_public_key(bytes.fromhex(body["publicKey"])), "rfc8032").verify(
        f"{header}.{payload}".encode(), bytes.fromhex(sig)
    )
