"""The formats of a command through a relay, against mccontrol-spec's shared vectors."""

import json
import pathlib
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.meshcore_homeassistant.lou import keys, mcc3, relay

VECTORS = json.loads((pathlib.Path(__file__).parent / "vectors" / "mcc3-vectors.json").read_text(encoding="utf-8"))
SEED, NODE, OTHER = VECTORS["keys"]["seeds"]["command"], VECTORS["keys"]["public"]["node"], VECTORS["keys"]["public"]["other_node"]
OWNER = {name: bytes.fromhex(key) for name, key in VECTORS["keys"]["owner"].items()}
RID = bytes(range(16))
BODY = bytes.fromhex(VECTORS["forwards"][0]["body"])


def _named(kind):
    return [pytest.param(v, id=v["name"][:40]) for v in VECTORS[kind]]


def _refused(kind):
    return [pytest.param(v, id=v["name"][:60]) for v in VECTORS["refusals"] if v["kind"] == kind]


def test_the_keys_for_the_mesh_and_for_a_relay():
    secret = keys.shared_secret(SEED, NODE)
    assert relay.mesh_key(secret, NODE) == OWNER["mesh"] and relay.forward_key(secret, NODE) == OWNER["fwd"]


@pytest.mark.parametrize("v", _named("mesh_requests"))
def test_a_request_is_the_shared_one_byte_for_byte(v):
    body = relay.seal_request(SEED, NODE, OWNER["mesh"], v["counter"], v["expiry"], v["command"], v["flags"])
    assert len(body) == relay.BODY and body == bytes.fromhex(v["request"])[4:]  # a companion's tag comes first there


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"command": "x" * 58}, "57 bytes"),
        ({"command": "å" * 29}, "57 bytes"),  # 29 characters, 58 bytes
        ({"command": "a|b"}, "'|'"),
        ({"command": ""}, "printable"),
        ({"flags": 1}, "flags"),
        ({"counter": 0}, "never 0"),
        ({"expiry": 0}, "never 0"),
        ({"target_key_hex": NODE[:8]}, "whole public key"),
    ],
)
def test_a_request_that_no_node_would_take_is_not_sealed(change, says):
    right = {"target_key_hex": NODE, "counter": 7, "expiry": 1795000000, "command": "ver", "flags": 0}
    with pytest.raises(mcc3.SealError, match=says):
        relay.seal_request(SEED, k_mesh=OWNER["mesh"], **{**right, **change})


@pytest.mark.parametrize("zeros", [0, 1, 15])
def test_an_answer_opens_also_when_the_mesh_filled_it_with_zeros(zeros):
    v = VECTORS["mesh_responses"][0]
    got = relay.open_response(OWNER["cmd"], bytes.fromhex(v["response"])[4:] + bytes(zeros))
    assert got == {name: v[name] for name in ("counter", "code", "clock", "reply")}


def test_an_answer_with_a_whole_block_of_zeros_or_too_short_is_refused():
    response = bytes.fromhex(VECTORS["mesh_responses"][0]["response"])[4:]
    for data, outcome in (
        (response + bytes(16), "sig-invalid"),
        (response[:-1], "sig-invalid"),
        (response + b"\x01", "sig-invalid"),  # only zeros are filling
        (response[: relay.RESPONSE_MIN - 1], "bad-fields"),
        (response[:13] + bytes(relay.RESPONSE_MIN - 13), "sig-invalid"),  # nothing left to take away
        (b"\x41" + response[1:], "bad-fields"),
        (b"", "bad-fields"),
    ):
        with pytest.raises(mcc3.Refused) as refused:
            relay.open_response(OWNER["cmd"], data)
        assert refused.value.outcome == outcome


@pytest.mark.parametrize("v", _refused("mesh_response"))
def test_an_altered_answer_is_refused(v):
    with pytest.raises(mcc3.Refused) as refused:
        relay.open_response(bytes.fromhex(v["keys"]["cmd"]), bytes.fromhex(v["input"])[4:])
    assert refused.value.outcome == v["outcome"]


def test_a_forward_is_the_shared_one_byte_for_byte():
    v = VECTORS["forwards"][0]
    assert v["payload"] == relay.seal_forward(
        OWNER["fwd"], NODE, v["counter"], v["expiry"], bytes.fromhex(v["rid"]), v["target"], v["route"],
        bytes.fromhex(v["body"]), nonce=bytes.fromhex(v["nonce"]),
    )  # fmt: skip


def test_a_flood_and_a_path_stand_where_the_relay_reads_them():
    """The shared flood has three bytes in its path field that are no path, so it cannot be made here."""
    path = bytes(range(1, 58))
    payload = relay.seal_forward(OWNER["fwd"], NODE, 9, 1795000000, RID, OTHER, relay.ROUTE_DIRECT, BODY, 57, path)
    raw = mcc3._unb64(payload)
    plain = mcc3._aead(OWNER["fwd"], raw[2:14], raw[:14]).decrypt_and_verify(raw[14:-16], raw[-16:])
    assert (plain[8:24], plain[24:56].hex().upper(), plain[56:58]) == (RID, OTHER, bytes([0, 57]))
    assert (plain[58:115], plain[115], plain[116:]) == (path, 132, BODY)
    flood = mcc3._unb64(relay.seal_forward(OWNER["fwd"], NODE, 9, 1795000000, RID, OTHER, relay.ROUTE_FLOOD, BODY))
    assert mcc3._aead(OWNER["fwd"], flood[2:14], flood[:14]).decrypt_and_verify(flood[14:-16], flood[-16:])[56:58] == b"\x01\x00"


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"target_key_hex": NODE}, "itself"),
        ({"target_key_hex": "short"}, "whole public key"),
        ({"relay_key_hex": ""}, "whole public key"),
        ({"rid": RID[:15]}, "16 bytes"),
        ({"route": 2}, "route"),  # over the relay's own region: not offered here
        ({"route": 3}, "route"),
        ({"path_len": 1}, "path"),
        ({"path_len": 58, "path": bytes(58)}, "path"),
        ({"path_len": 0xC1, "path": bytes(4)}, "path"),
        ({"body": BODY[:-1]}, "132"),
        ({"body": b"\xc1" + BODY[1:]}, "132"),
        ({"counter": 0}, "never 0"),
    ],
)
def test_a_forward_that_a_relay_would_refuse_is_not_sealed(change, says):
    right = {"relay_key_hex": NODE, "counter": 9, "expiry": 1795000000, "rid": RID, "target_key_hex": OTHER, "route": 0, "body": BODY}
    with pytest.raises(mcc3.SealError, match=says):
        relay.seal_forward(OWNER["fwd"], **{**right, **change})


@pytest.mark.parametrize("v", _named("forward_results"))
def test_a_result_opens_and_its_answer_too(v):
    got = relay.open_forward_result(OWNER["fwd"], v["payload"])
    assert got["name"] == v["status_name"] and got["path"].hex().upper() == v["path"]
    assert {k: got[k] for k in ("counter", "status", "clock", "sent", "snr", "path_len")} == {
        k: v[k] for k in ("counter", "status", "clock", "sent", "snr", "path_len")
    }
    assert got["response"].hex().upper() == v["response"]
    if got["status"] == relay.ANSWERED:
        assert relay.open_response(OWNER["cmd"], got["response"])["reply"] == "OK"


@pytest.mark.parametrize("v", _refused("forward_result"))
def test_an_altered_result_is_refused(v):
    with pytest.raises(mcc3.Refused) as refused:
        relay.open_forward_result(bytes.fromhex(v["keys"]["fwd"]), v["input"])
    assert refused.value.outcome == v["outcome"]


def _result(status=0, path_len=0xFF, length=0):
    """Rightly sealed, with fields a relay of ours would not write."""
    plain = mcc3._u32(9) + bytes([status]) + mcc3._u32(1795000005) + bytes([1, 0x80, path_len]) + bytes(64) + bytes([length])
    head = bytes([relay.KIND_FORWARD_RESULT]) + bytes(12)
    sealed, tag = mcc3._aead(OWNER["fwd"], bytes(12), head).encrypt_and_digest(plain + bytes(256 - len(plain)))
    return keys.b64(head + sealed + tag)


def test_a_result_with_a_status_from_a_newer_relay_opens_and_impossible_lengths_do_not():
    got = relay.open_forward_result(OWNER["fwd"], _result(status=len(relay.STATUSES), length=relay.MAX_RESPONSE))
    assert got["name"] is None and got["snr"] is None and len(got["response"]) == relay.MAX_RESPONSE
    for change in ({"length": relay.MAX_RESPONSE + 1}, {"path_len": 0xC1}):
        with pytest.raises(mcc3.Refused) as refused:
            relay.open_forward_result(OWNER["fwd"], _result(**change))
        assert refused.value.outcome == "bad-fields"


NOW = 1798150000


def _node(key, ago=60, relays=True, owner="A", catcher=None, source="alive"):
    heard = None if ago is None else datetime.fromtimestamp(NOW - ago, UTC)
    return SimpleNamespace(key=key, owner=owner, extra={"relay": relays}, last_heard=heard, catcher=catcher, source=source)


def _target(caught_by=None, hops=0):
    catcher = SimpleNamespace(key=caught_by, hops=hops) if caught_by else None
    node = _node("T", catcher=catcher)
    node.extra = {}  # an announce does not say
    return node


@pytest.mark.parametrize(
    ("target", "nodes", "want"),
    [
        (_target("near"), [_node("new", 1), _node("near", 900)], ("near", relay.ROUTE_DIRECT)),  # it heard the target itself
        (_target("far", hops=2), [_node("new", 1), _node("far", 900)], ("far", relay.ROUTE_FLOOD)),
        (_target("stranger"), [_node("old", 900), _node("new", 1)], ("new", relay.ROUTE_FLOOD)),
        (_target(), [_node("old", 900), _node("new", 1)], ("new", relay.ROUTE_FLOOD)),
        (_target("near"), [_node("near", relays=False), _node("new")], ("new", relay.ROUTE_FLOOD)),
        (_target(), [_node("a", relay.ONLINE_SECS - 1)], ("a", relay.ROUTE_FLOOD)),
        (_target(), [_node("a", relay.ONLINE_SECS)], None),  # gone quiet
        (_target(), [_node("a", None)], None),  # never said when
        (_target(), [_node("a", relays=False)], None),
        (_target(), [_node("a", relays=None)], None),  # an announce or an old node does not say
        (_target(), [_node("a", owner="B")], None),  # on another command key
        (_target(), [_node("T")], None),  # itself
        (_target(), [_node("a", 1, source="announce")], None),  # no Wi-Fi: the forward would never reach it
        (_target("a"), [_node("a", 1, source="announce"), _node("b", 900)], ("b", relay.ROUTE_FLOOD)),
        (_target(), [], None),
    ],
)
def test_the_relay_is_the_node_that_heard_it_else_the_one_heard_last(target, nodes, want):
    got = relay.pick(nodes, target, NOW)
    assert (got and (got[0].key, got[1])) == want
    assert relay.pick(nodes[::-1], target, NOW) == got  # whatever the order
