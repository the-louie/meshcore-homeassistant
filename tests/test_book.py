"""The owner's node book (W-42j): the vendored book code against the spec's `book` vectors, and
Home Assistant as a full peer: a book written by another peer adds and removes devices, what the
nodes' messages say is written back at most once a minute, a removal here is a removal there,
`add_node`, switching it off clears the server's copy, and a new key writes under its new ID."""

from __future__ import annotations

from datetime import timedelta
import json
import pathlib
import random
import secrets
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.meshcore_homeassistant import hub as hub_module
from custom_components.meshcore_homeassistant import async_remove_config_entry_device
from custom_components.meshcore_homeassistant import book_store
from custom_components.meshcore_homeassistant.const import CONF_BOOK, DOMAIN
from custom_components.meshcore_homeassistant.hub import BOOK_NOT_HEARD_MODEL, LouHub
from custom_components.meshcore_homeassistant.lou import book, keys, mcc3

from .conftest import OWNER_SEED
from .sealing import alive_payload, announce_entry

FREEZER = None
VECTORS = pathlib.Path(__file__).parent / "vectors"
VEC = json.loads((VECTORS / "mcc3-vectors.json").read_text(encoding="utf-8"))["book"]
NAMES = json.loads((VECTORS / "book-names.json").read_text(encoding="utf-8"))["names"]
NODE_SEED = "A0A1A2A3A4A5A6A7A8A9AAABACADAEAFB0B1B2B3B4B5B6B7B8B9BABBBCBDBEBF"
NODE = keys.public_key_hex(NODE_SEED)
SOLAR_SEED = "C0C1C2C3C4C5C6C7C8C9CACBCCCDCECFD0D1D2D3D4D5D6D7D8D9DADBDCDDDEDF"
SOLAR = keys.public_key_hex(SOLAR_SEED)
OTHER_SEED = "3132333435363738393A3B3C3D3E3F404142434445464748494A4B4C4D4E4F50"
ALIVE = {
    "boot": 3, "sequence": 5, "uptime": 3600, "clock": 1795000000, "last_counter": 7, "interval": 900,
    "flags": 0x0A, "mesh": 2, "fingerprint": "ED54A59F", "via": 0, "version": "lou-21-rc",
    "region": "se-jkp", "name": "SE-JKP-LOUTEST",
}
ANNOUNCE = {
    "boot": 7, "sequence": 2, "uptime": 86400, "clock": 1795003600, "last_counter": 12, "flags": 0x08,
    "battery_mv": 3987, "version": "lou-21-arrc", "name": "SE-JKP-Solar",
}


def doc(nodes=None, at=1796000000, by="cli"):
    return {"v": 1, "at": at, "by": by, "nodes": nodes or {}}


# -- the vectors -----------------------------------------------------------------------------


def test_the_vectors_are_for_the_test_owner_and_nodes():
    assert VEC["keys"]["command_seed"] == OWNER_SEED and VEC["keys"]["command_key"] == keys.public_key_hex(OWNER_SEED)
    assert NODE in VEC["sealed"]["doc"]["nodes"] and SOLAR in VEC["sealed"]["doc"]["nodes"]


def test_keys_and_topic():
    id_hex, key = book.book_ids(OWNER_SEED)
    assert id_hex == VEC["keys"]["id"] and key.hex().upper() == VEC["keys"]["k_book"]
    assert book.topic(id_hex) == VEC["keys"]["topic"]
    assert book.book_ids(OTHER_SEED)[0] == VEC["keys"]["other_owner_id"]


def test_constants():
    c = VEC["constants"]
    assert list(book.SIZES) == c["sizes"] and book.MAX_BODY == c["max_body"]
    assert (book.KIND, book.FORMAT, book.HEAD, book.BLOCK, book.MAX_BLOCKS) == (
        c["kind"], c["format"], c["head"], c["block"], c["max_blocks"])
    assert (book.INFO_ID, book.INFO_KEY, book.SIG_LABEL.decode()) == (
        c["hkdf_info"]["id"], c["hkdf_info"]["key"], c["sig_label"])
    assert list(book.PLAIN_FIELDS) == c["plain_fields"] and list(book.RELAY_FIELDS) == c["relay_fields"]
    assert "ha" in c["by"]


def test_seal_and_open_the_vector():
    s = VEC["sealed"]
    payload = book.seal_body(OWNER_SEED, bytes.fromhex(s["body"]), s["counter"], nonce=bytes.fromhex(s["nonce"]))
    assert payload == s["payload"] and len(keys.unb64(payload)) == s["bytes"]
    counter, opened = book.open_book(OWNER_SEED, VEC["keys"]["id"], payload)
    assert counter == s["counter"] and opened == s["doc"]
    assert book.canonical(opened).decode() == s["canonical"]
    assert book.inflate(bytes.fromhex(s["body"])).decode() == s["canonical"]


def test_the_refusals_in_the_vectors():
    for case in VEC["refusals"]:
        with pytest.raises(book.Refused) as exc:
            book.open_book(OWNER_SEED, case["id"], case["payload"], last_counter=case["last_counter"])
        assert exc.value.outcome == case["outcome"], case["name"]


def test_an_equal_counter_opens_and_every_flipped_byte_is_refused():
    id_hex = book.book_ids(OWNER_SEED)[0]
    payload = book.seal_book(OWNER_SEED, doc({NODE: {"added": 1, "removed": None, "f": {}}}), 50)
    assert book.open_book(OWNER_SEED, id_hex, payload, last_counter=50)[0] == 50
    raw = keys.unb64(payload)
    for i in range(0, len(raw), 7):
        with pytest.raises(book.Refused):
            book.open_book(OWNER_SEED, id_hex, keys.b64(raw[:i] + bytes([raw[i] ^ 1]) + raw[i + 1:]))


def test_the_merge_cases_in_the_vectors():
    for case in VEC["merges"]:
        assert book.merge(case["a"], case["b"]) == case["merged"], case["name"]
        assert book.merge(case["b"], case["a"]) == case["merged"], case["name"]
        assert {k: book.listed(e) for k, e in case["merged"]["nodes"].items()} == case["listed"]


def _random_doc(rng):
    nodes = {}
    for key in rng.sample([NODE, SOLAR, "A" * 64], rng.randint(0, 3)):
        f = {name: [rng.choice(["x", "y", 1, None, True]), rng.choice([1, 2, 3])]
             for name in rng.sample(book.PLAIN_FIELDS, rng.randint(0, 4))}
        if rng.random() < 0.5:
            f["relayHears"] = {r: [{"hears": rng.random() < .5, "snr": rng.choice([-6.5, 2])}, rng.choice([1, 2])]
                               for r in rng.sample([NODE, SOLAR], rng.randint(1, 2))}
        nodes[key] = {"added": rng.choice([None, 1, 5]), "removed": rng.choice([None, 2, 5]), "f": f}
    return doc(nodes, at=rng.choice([1, 2]), by=rng.choice(book.BY))


def test_merge_is_commutative_idempotent_and_associative():
    rng = random.Random(42)
    for _ in range(200):
        a, b, c = (_random_doc(rng) for _ in range(3))
        assert book.merge(a, b) == book.merge(b, a)
        assert book.merge(a, a) == a
        assert book.merge(book.merge(a, b), c) == book.merge(a, book.merge(b, c))


def test_prune_drops_removed_fields_first():
    nodes = {secrets.token_hex(32).upper(): {"added": 1, "removed": None if i < 10 else 1000 + i,
                                             "f": {"name": [secrets.token_hex(40), 1]}} for i in range(90)}
    out = book.prune(doc(nodes))
    assert book.fits(out) and all(k in out["nodes"] for k, e in nodes.items() if book.listed(e))
    assert all("f" not in e for e in out["nodes"].values() if not book.listed(e))


# -- Home Assistant as a peer ------------------------------------------------------------------


class Broker:
    """The command server for one test: keeps retained messages and hands every publish on the
    book topic back to the hub, as the broker does for a subscriber."""

    def __init__(self, hass, hub):
        self.hass, self.hub, self.retained, self.books = hass, hub, {}, []

    def publish(self, topic, payload, qos=0, retain=False):
        if retain:
            self.retained[topic] = payload
            if topic.startswith("mcc/book/"):
                self.books.append((topic, payload))
        if topic == self.hub.book_topic and self.hub.book_on:
            self.deliver(topic, payload)
        return SimpleNamespace(rc=0, wait_for_publish=lambda timeout=None: None, is_published=lambda: True)

    def deliver(self, topic, payload, retain=True):
        msg = SimpleNamespace(topic=topic, payload=payload.encode() if isinstance(payload, str) else payload,
                              retain=retain)
        self.hub._on_message(None, None, msg)

    def peer_writes(self, document, counter):
        """Another mccontrol with the same key writes the book."""
        payload = book.seal_book(OWNER_SEED, document, counter)
        self.retained[self.hub.book_topic] = payload
        self.deliver(self.hub.book_topic, payload)

    def server_book(self):
        payload = self.retained.get(self.hub.book_topic)
        return book.open_book(OWNER_SEED, self.hub.book_id, payload)[1] if payload else None


async def _start(hass, config_entry, mqtt_client, retained_book=None):
    """Set up the entry, connect, take the retained book (or wait for none)."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    hub = config_entry.runtime_data
    broker = Broker(hass, hub)
    mqtt_client.publish.side_effect = broker.publish
    hub._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=False))
    await hass.async_block_till_done()
    if retained_book is not None:
        broker.peer_writes(*retained_book)
    _later(hass, 3)
    await hass.async_block_till_done()
    return hub, broker


@pytest.fixture(autouse=True)
def _clock(freezer):
    """The hub's minute between writes is wall-clock time: the tests move it."""
    global FREEZER
    FREEZER = freezer
    yield


def _later(hass, secs):
    FREEZER.tick(timedelta(seconds=secs))
    async_fire_time_changed(hass)


async def _settle(hass, secs=61):
    """Let the write wait out its minute."""
    await hass.async_block_till_done()
    _later(hass, secs)
    await hass.async_block_till_done()


def _device(hass, key):
    return dr.async_get(hass).async_get_device(identifiers={(DOMAIN, key)})


def _alive(hub, key=NODE, **over):
    hub._on_message(None, None, SimpleNamespace(
        topic=f"mcc/alive/{key}", payload=alive_payload(OWNER_SEED, key, dict(ALIVE, **over)).encode(), retain=True))


async def _stop(hass, config_entry):
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_a_peers_book_adds_an_unheard_node_and_then_removes_it(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    assert mqtt_client.subscribe.call_args_list[-1].args[0] == hub.book_topic
    broker.peer_writes(doc({SOLAR: {"added": 1795000000, "removed": None,
                                    "f": {"name": ["Meadow", 1795000000], "ver": ["lou-21-arrc", 1795000000]}}}),
                       1796000000)
    await hass.async_block_till_done()
    device = _device(hass, SOLAR)
    assert device is not None and device.name == "Meadow" and device.sw_version == "lou-21-arrc"
    assert device.model == BOOK_NOT_HEARD_MODEL and SOLAR not in hub.nodes
    entities = er.async_entries_for_device(er.async_get(hass), device.id)
    assert entities and all(hass.states.get(e.entity_id).state == "unavailable" for e in entities)

    # the peer removes it: the device goes
    broker.peer_writes(doc({SOLAR: {"added": 1795000000, "removed": 1796000100, "f": {}}}), 1796000100)
    await hass.async_block_till_done()
    assert _device(hass, SOLAR) is None
    await _stop(hass, config_entry)


async def test_a_heard_node_removed_by_a_peer_stays_hidden_when_heard_again(hass, config_entry, mqtt_client,
                                                                            file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await hass.async_block_till_done()
    assert NODE in hub.nodes and _device(hass, NODE) is not None
    removal = {"added": None, "removed": int(dt_util.utcnow().timestamp()) + 5, "f": {}}
    broker.peer_writes(doc({NODE: removal}), int(dt_util.utcnow().timestamp()) + 5)
    await hass.async_block_till_done()
    assert NODE not in hub.nodes and _device(hass, NODE) is None
    _alive(hub, sequence=6)  # heard again: evidence only
    await hass.async_block_till_done()
    assert NODE not in hub.nodes and _device(hass, NODE) is None
    assert not book.listed(hub.book_doc["nodes"][NODE])
    await _stop(hass, config_entry)


async def test_alive_evidence_is_written_at_most_once_a_minute(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await hass.async_block_till_done()
    await _settle(hass, 1)
    assert len(broker.books) == 1
    written = broker.server_book()
    assert written["by"] == "ha"
    f = written["nodes"][NODE]["f"]
    assert (f["name"][0], f["ver"][0], f["meshOnly"][0]) == ("SE-JKP-LOUTEST", "lou-21-rc", False)
    now = dt_util.utcnow().timestamp()  # what the node runs is news; the name it gave itself yields to any other
    assert f["name"][1] == 1 and all(0 <= now - f[n][1] < 120 for n in ("ver", "meshOnly"))
    assert written["nodes"][NODE]["added"] is None  # evidence never adds
    # the same values again write nothing; a new version waits for the minute
    _alive(hub, sequence=6)
    await _settle(hass, 1)
    assert len(broker.books) == 1
    _alive(hub, sequence=7, version="lou-22-rc")
    await _settle(hass, 1)
    assert len(broker.books) == 1 and await hub.book_flush() == "waiting"
    await _settle(hass)
    assert len(broker.books) == 2 and broker.server_book()["nodes"][NODE]["f"]["ver"][0] == "lou-22-rc"
    # an announce: meshOnly true
    hub._on_message(None, None, SimpleNamespace(
        topic=f"mcc/node/{SOLAR}", payload=announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE).encode(), retain=True))
    await _settle(hass)
    assert broker.server_book()["nodes"][SOLAR]["f"]["meshOnly"][0] is True
    await _stop(hass, config_entry)


async def test_removing_a_device_in_home_assistant_writes_a_removal(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await _settle(hass)
    device = _device(hass, NODE)
    assert await async_remove_config_entry_device(hass, config_entry, device)
    dr.async_get(hass).async_update_device(device.id, remove_config_entry_id=config_entry.entry_id)
    await _settle(hass)
    assert not book.listed(broker.server_book()["nodes"][NODE])
    _alive(hub, sequence=9)
    await hass.async_block_till_done()
    assert NODE not in hub.nodes and _device(hass, NODE) is None
    # the owner adds it back: its entities went this run, so the entry reloads and it returns
    await hass.services.async_call(DOMAIN, "add_node", {"node": NODE}, blocking=True)
    await hass.async_block_till_done()
    again = config_entry.runtime_data
    assert again is not hub and book.listed(again.book_doc["nodes"][NODE])
    mqtt_client.publish.side_effect = Broker(hass, again).publish
    _alive(again, sequence=10)
    await hass.async_block_till_done()
    assert NODE in again.nodes and hass.states.get(_entity(hass, NODE)).state != "unavailable"
    await _stop(hass, config_entry)


def _entity(hass, key):
    return er.async_entries_for_device(er.async_get(hass), _device(hass, key).id)[0].entity_id


async def test_add_node_lists_it_again_and_names_it(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client,
                               (doc({SOLAR: {"added": 1795000000, "removed": 1795600000, "f": {}}}), 1796000000))
    assert _device(hass, SOLAR) is None
    await hass.services.async_call(DOMAIN, "add_node", {"node": SOLAR.lower(), "name": "Hill"}, blocking=True)
    await _settle(hass)
    entry = broker.server_book()["nodes"][SOLAR]
    assert book.listed(entry) and entry["f"]["name"][0] == "Hill"
    assert _device(hass, SOLAR).name == "Hill"
    from homeassistant.exceptions import ServiceValidationError

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "add_node", {"node": "nope"}, blocking=True)
    await _stop(hass, config_entry)


async def test_a_name_changed_in_home_assistant_is_never_written(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await _settle(hass)
    registry = dr.async_get(hass)
    registry.async_update_device(_device(hass, NODE).id, name_by_user="Kitchen")
    _alive(hub, sequence=6, name="SE-JKP-RENAMED")
    broker.peer_writes(book.merge(broker.server_book(), doc({SOLAR: {"added": 1, "removed": None, "f": {}}})),
                       hub.book_counter + 1)
    await _settle(hass)
    assert "Kitchen" not in json.dumps(broker.server_book())
    assert broker.server_book()["nodes"][NODE]["f"]["name"][0] == "SE-JKP-RENAMED"
    assert _device(hass, NODE).name_by_user == "Kitchen"
    await _stop(hass, config_entry)


MINE = {"added": 1795000000, "removed": None, "f": {"name": ["My label", 1795000000]}}


async def test_a_restart_keeps_the_name_the_node_reported(hass, config_entry, mqtt_client, file_upload_ready):
    """The operator, 2026-12-28: the name the node reports is the one shown. The owner's name in the
    list is for a node never heard, and a node without Wi-Fi can be silent for hours after a restart."""
    listed = (doc({NODE: MINE}), 1796000000)
    hub, _broker = await _start(hass, config_entry, mqtt_client, listed)
    assert _device(hass, NODE).name == "My label"  # never heard: the only name there is
    _alive(hub)
    await _settle(hass)
    heard = _device(hass, NODE)
    assert heard.name == "SE-JKP-LOUTEST" and heard.model != BOOK_NOT_HEARD_MODEL
    for start in range(2):  # the second one starts from what the first one left
        await _stop(hass, config_entry)
        hub, broker = await _start(hass, config_entry, mqtt_client, listed)
        await _settle(hass)
        silent = _device(hass, NODE)
        assert NODE not in hub.nodes and (silent.name, silent.model) == (heard.name, heard.model), start
        assert hass.states.get(_entity(hass, NODE)).state == "unavailable"
        assert hub.book_doc["nodes"][NODE]["f"]["name"][0] == "My label"  # the list is the owner's
    # a newer version in the list is shown, the name still stays, and the device still counts as heard:
    # marked as never heard here, the next restart would give it the list's name
    newer = {**MINE, "f": {**MINE["f"], "ver": ["lou-99-arrc", int(time.time())]}}
    broker.peer_writes(doc({NODE: newer}), hub.book_counter + 1)
    await hass.async_block_till_done()
    newer_version = _device(hass, NODE)
    assert (newer_version.name, newer_version.sw_version) == (heard.name, "lou-99-arrc")
    assert newer_version.model == heard.model
    _alive(hub, sequence=9, name="SE-JKP-RENAMED")  # heard again under a new name
    await _settle(hass)
    assert _device(hass, NODE).name == "SE-JKP-RENAMED"
    await _stop(hass, config_entry)


@pytest.mark.parametrize("ver", [None, ["", 1797000000], [7, 1797000000], "lou-22"],
                         ids=["none", "an empty one", "a number", "no date"])
async def test_a_restart_keeps_the_version_when_the_list_has_none(hass, config_entry, mqtt_client, file_upload_ready,
                                                                  ver):
    """Silent after a restart, a node still runs what it last reported. Our own copy of the list has that
    too, so it is taken away here (a damaged file): then only the device knows."""
    hub, _broker = await _start(hass, config_entry, mqtt_client, (doc({NODE: MINE}), 1796000000))
    assert _device(hass, NODE).sw_version is None  # never heard, and none in the list
    _alive(hub)
    await _settle(hass)
    heard = _device(hass, NODE).sw_version
    assert heard
    await _stop(hass, config_entry)
    listed = {**MINE, "f": {**MINE["f"], **({"ver": ver} if ver is not None else {})}}
    await book_store(hass, config_entry.entry_id).async_remove()
    hass.data[DOMAIN]["book_stores"].clear()  # a removed Store still hands out what it had not saved
    hub, broker = await _start(hass, config_entry, mqtt_client, (doc({NODE: listed}), 1796000001))
    await _settle(hass)
    assert NODE not in hub.nodes and _device(hass, NODE).sw_version == heard
    # and one in the list is still shown
    broker.peer_writes(doc({NODE: {**MINE, "f": {**MINE["f"], "ver": ["lou-99-arrc", int(time.time())]}}}), hub.book_counter + 1)
    await hass.async_block_till_done()
    assert _device(hass, NODE).sw_version == "lou-99-arrc"
    await _stop(hass, config_entry)


async def test_a_node_never_heard_follows_the_list(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client, (doc({NODE: MINE}), 1796000000))
    renamed = {**MINE, "f": {"name": ["Another label", 1797000000]}}
    broker.peer_writes(doc({NODE: renamed}), hub.book_counter + 1)
    await hass.async_block_till_done()
    device = _device(hass, NODE)
    assert device.name == "Another label" and device.model == BOOK_NOT_HEARD_MODEL
    await _stop(hass, config_entry)


@pytest.mark.parametrize("at", [0, 1795000000], ids=["a name from before the book", "a dated name"])
@pytest.mark.parametrize("waits", [(), (3,), (3, 1)], ids=["in time", "after the wait", "after our first write"])
async def test_a_first_start_keeps_the_owners_name(hass, config_entry, mqtt_client, file_upload_ready, waits, at):
    """The server sends the alive messages before the list, and the list may be late: the name the
    node gave itself must not win over the owner's, whenever the list comes."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    hub = config_entry.runtime_data
    broker = Broker(hass, hub)
    mqtt_client.publish.side_effect = broker.publish
    hub._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=False))
    _alive(hub)
    await hass.async_block_till_done()
    for secs in waits:
        _later(hass, secs)
        await hass.async_block_till_done()
    assert len(broker.books) == (1 if waits == (3, 1) else 0)  # no list came: ours is written
    broker.peer_writes(doc({NODE: {**MINE, "f": {"name": ["My label", at]}}}), int(dt_util.utcnow().timestamp()) + 5)
    for own in broker.books[:len(waits) // 2]:  # the echo of our own first write can come after it
        broker.deliver(*own)
    await _settle(hass)
    await _settle(hass)
    kept = ["My label", at or hub_module.BOOK_REAL_TIME]  # one with no date gets the oldest real one
    assert broker.server_book()["nodes"][NODE]["f"]["name"] == kept
    assert hub.book_doc["nodes"][NODE]["f"]["name"] == kept

    _alive(hub, sequence=9, name="SE-JKP-RENAMED")  # the node itself is renamed: the owner's name stays
    await _settle(hass)
    assert hub.nodes[NODE].name == "SE-JKP-RENAMED"
    assert broker.server_book()["nodes"][NODE]["f"]["name"] == kept
    await _stop(hass, config_entry)


async def test_a_dated_name_that_was_the_nodes_own_follows_a_rename(hass, config_entry, mqtt_client, file_upload_ready):
    """Earlier versions wrote the node's own name with a real date. Nobody made that name up."""
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub, sequence=8, name="SE-JKP-OLD")
    await _settle(hass)
    listed = doc({NODE: {**MINE, "f": {"name": ["SE-JKP-OLD", 1795000000]}}})
    broker.peer_writes(listed, hub.book_counter + 1)
    await _settle(hass)
    _alive(hub, sequence=9, name="SE-JKP-NEW")
    await hass.async_block_till_done()
    broker.peer_writes(listed, hub.book_counter + 1)  # a tool that has not seen it yet writes its copy first
    await _settle(hass)
    name, renamed_at = broker.server_book()["nodes"][NODE]["f"]["name"]
    assert name == "SE-JKP-NEW" and 0 <= dt_util.utcnow().timestamp() - renamed_at < 120  # learnt now
    await _stop(hass, config_entry)


@pytest.mark.parametrize("listed", ["My label", "SE-JKP-Solar"], ids=["the owner's own", "the announced one"])
async def test_an_old_announce_before_the_alive_message_is_no_rename(hass, config_entry, mqtt_client,
                                                                     file_upload_ready, listed):
    mine = {**MINE, "f": {"name": [listed, 1795000000]}}
    hub, broker = await _start(hass, config_entry, mqtt_client,
                               (doc({SOLAR: mine}), 1796000000))
    hub._on_message(None, None, SimpleNamespace(
        topic=f"mcc/node/{SOLAR}", payload=announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE).encode(), retain=True))
    _alive(hub, SOLAR, name="SE-JKP-SOLAR-2")  # the name it has had since it was last announced
    await _settle(hass)
    await _settle(hass)
    assert hub.nodes[SOLAR].name == "SE-JKP-SOLAR-2"
    assert broker.server_book()["nodes"][SOLAR]["f"]["name"] == [listed, 1795000000]
    await _stop(hass, config_entry)


async def test_a_nodes_own_name_is_kept_up_to_date_and_yields_to_the_owners(hass, config_entry, mqtt_client,
                                                                            file_upload_ready):
    """No name from the owner: the newest own name is written, also when it first came in an old
    announce or was blank. Its time stays so low that the owner's name wins afterwards."""
    hub, broker = await _start(hass, config_entry, mqtt_client)
    hub._on_message(None, None, SimpleNamespace(
        topic=f"mcc/node/{SOLAR}", payload=announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE).encode(), retain=True))
    await hass.async_block_till_done()
    assert hub.book_doc["nodes"][SOLAR]["f"]["name"] == ["SE-JKP-Solar", 1]
    _alive(hub, SOLAR, name="SE-JKP-SOLAR-2")
    await hass.async_block_till_done()
    assert hub.book_doc["nodes"][SOLAR]["f"]["name"] == ["SE-JKP-SOLAR-2", 2]
    _alive(hub, SOLAR, name="SE-JKP-SOLAR-3", sequence=9)
    await hass.async_block_till_done()
    assert hub.book_doc["nodes"][SOLAR]["f"]["name"] == ["SE-JKP-SOLAR-3", 3]
    await _settle(hass)
    broker.peer_writes(doc({SOLAR: MINE}), int(dt_util.utcnow().timestamp()) + 5)
    await _settle(hass)
    await _settle(hass)
    assert broker.server_book()["nodes"][SOLAR]["f"]["name"] == ["My label", 1795000000]
    await _stop(hass, config_entry)


@pytest.mark.parametrize("at", [0, 1795000000], ids=["a name from before the book", "a dated name"])
async def test_a_blank_name_before_the_real_one_is_no_rename(hass, config_entry, mqtt_client, file_upload_ready, at):
    label = {**MINE, "f": {"name": ["My label", at]}}
    hub, broker = await _start(hass, config_entry, mqtt_client, (doc({NODE: label}), 1796000000))
    _alive(hub, name="")
    _alive(hub, sequence=6)
    await _settle(hass)
    await _settle(hass)
    assert hub.nodes[NODE].name == "SE-JKP-LOUTEST"
    assert broker.server_book()["nodes"][NODE]["f"]["name"] == ["My label", at or hub_module.BOOK_REAL_TIME]
    await _stop(hass, config_entry)


@pytest.mark.parametrize("name", [["", 0], [None, 0], [5, 0]])
async def test_an_undated_name_that_is_no_name_is_not_the_owners(hass, config_entry, mqtt_client, file_upload_ready,
                                                                 name):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await hass.async_block_till_done()
    broker.peer_writes(doc({NODE: {**MINE, "f": {"name": name}}, SOLAR: {"added": 1, "removed": None}}), 1796000000)
    await _settle(hass)
    assert hub.book_doc["nodes"][NODE]["f"]["name"] == ["SE-JKP-LOUTEST", 1]
    hub.book_load({"doc": doc({NODE: {**MINE, "f": {"name": name}}})})  # nor when it was kept here: replaced
    _alive(hub, sequence=6)
    await hass.async_block_till_done()
    assert hub.book_doc["nodes"][NODE]["f"]["name"] == ["SE-JKP-LOUTEST", 1]
    await _stop(hass, config_entry)


@pytest.mark.parametrize("case", NAMES, ids=lambda case: case["name"][:2])
async def test_the_name_cases_every_tool_shares(hass, config_entry, mqtt_client, file_upload_ready, case):
    """A live node is always shown by the name it says; what the list holds is the same in every tool."""
    hub, broker = await _start(hass, config_entry, mqtt_client)

    def listed(name):
        return doc({NODE: {**MINE, "f": {"name": name} if name else {}}})

    hub.book_load({"doc": listed(case["here"])})
    if case["book"]:
        broker.peer_writes(listed(case["book"]), 1796000000)
        await _settle(hass)
    _alive(hub, name=case["own"])
    await _settle(hass)
    await _settle(hass)
    assert broker.server_book()["nodes"][NODE]["f"]["name"] == case["kept"]
    await _stop(hass, config_entry)


async def test_an_undated_name_kept_here_wins_over_a_peers_own_name(hass, config_entry, mqtt_client,
                                                                    file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    hub.book_load({"doc": doc({NODE: {**MINE, "f": {"name": ["My label", 0]}}})})
    _alive(hub)
    await hass.async_block_till_done()
    assert hub.book_doc["nodes"][NODE]["f"]["name"] == ["My label", hub_module.BOOK_REAL_TIME]
    broker.peer_writes(doc({NODE: {**MINE, "f": {"name": ["SE-JKP-LOUTEST", 1]}}}), 1796000000)
    await _settle(hass)
    await _settle(hass)
    assert broker.server_book()["nodes"][NODE]["f"]["name"] == ["My label", hub_module.BOOK_REAL_TIME]
    await _stop(hass, config_entry)


async def test_a_peer_whose_clock_is_behind_keeps_its_node(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await _settle(hass)
    highest = hub.book_counter
    assert NODE in broker.server_book()["nodes"]
    # the peer never read our book: its own node only, and a counter five hours lower
    broker.peer_writes(doc({SOLAR: {"added": 1796000000, "removed": None, "f": {"name": ["Hill", 1796000000]}}}),
                       highest - 18000)
    await _settle(hass)
    assert set(broker.server_book()["nodes"]) == {NODE, SOLAR}
    assert _device(hass, SOLAR).name == "Hill" and hub.book_counter > highest
    await _stop(hass, config_entry)


async def test_a_clock_that_was_ahead_does_not_hold_the_next_write(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    await _settle(hass)   # no write waits from the start
    hub.book_last_write = time.time() + 7200
    _alive(hub)
    await hass.async_block_till_done()
    assert broker.server_book() is None, "a minute at most, not two hours"
    await _settle(hass)
    assert NODE in broker.server_book()["nodes"]
    await _stop(hass, config_entry)


async def test_the_owners_latest_act_wins_over_a_clock_that_was_ahead(hass, config_entry, mqtt_client, file_upload_ready):
    """A peer whose clock is five hours ahead added and named the node: a removal, a new name and
    what the node says itself are later acts, so they must not be undone by its times."""
    hub, broker = await _start(hass, config_entry, mqtt_client)
    ahead = int(time.time()) + 18000
    broker.peer_writes(doc({NODE: {"added": ahead, "removed": None,
                                   "f": {"name": ["Wrong", ahead], "ver": ["old", ahead]}}}), ahead)
    await hass.async_block_till_done()   # the peer's book is taken
    hub.book_add(NODE, "Mast")
    _alive(hub)
    await _settle(hass)
    fields = broker.server_book()["nodes"][NODE]["f"]
    assert fields["name"] == ["Mast", ahead + 1]
    assert fields["ver"][0] != "old" and fields["ver"][1] == ahead + 1
    hub.book_remove(NODE)
    await _settle(hass)
    entry = broker.server_book()["nodes"][NODE]
    assert entry["removed"] == ahead + 1 and not book.listed(entry)
    await _stop(hass, config_entry)


async def test_a_book_cut_to_size_is_written_once(hass, config_entry, mqtt_client, file_upload_ready):
    """120 listed nodes and 120 removed ones do not fit: the oldest removals are left out. The
    server's copy then differs from ours for good, which must not mean a write every minute."""
    hub, broker = await _start(hass, config_entry, mqtt_client)
    await _settle(hass)
    many = {secrets.token_hex(32).upper(): {"added": 1, "removed": None if i < 120 else 1000 + i, "f": {}}
            for i in range(240)}
    hub.book_set(book.merge(hub.book_doc, doc(many)))
    await _settle(hass)
    assert len(broker.books) == 1 and len(broker.server_book()["nodes"]) < 240 == len(hub.book_doc["nodes"])
    for _ in range(3):
        hub.book_schedule()
        await _settle(hass)
    assert len(broker.books) == 1
    # a change among the listed nodes is still written
    hub.book_add(next(k for k, e in many.items() if e["removed"] is None), "Mast")
    await _settle(hass)
    assert len(broker.books) == 2
    await _stop(hass, config_entry)


async def test_a_removal_that_would_be_cut_away_reaches_the_program_that_lists_the_node(
    hass, config_entry, mqtt_client, file_upload_ready
):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    await _settle(hass)
    many = {secrets.token_hex(32).upper(): {"added": 1, "removed": None if i < 120 else 1000 + i, "f": {}}
            for i in range(240)}
    hub.book_set(book.merge(hub.book_doc, doc(many)))
    await _settle(hass)
    oldest = min((k for k, e in many.items() if e["removed"]), key=lambda k: many[k]["removed"])
    assert oldest not in broker.server_book()["nodes"]
    listed = {k: e for k, e in many.items() if e["removed"] is None}
    broker.peer_writes(doc({**listed, oldest: {"added": 1, "removed": None, "f": {}}}), hub.book_counter + 1)
    await _settle(hass)
    assert not book.listed(broker.server_book()["nodes"][oldest])
    await _stop(hass, config_entry)


async def test_a_book_the_server_holds_is_not_too_big_here(hass, config_entry, mqtt_client, file_upload_ready):
    """Another program's DEFLATE can be smaller: what it could write needs no write from here."""
    hub, _broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await _settle(hass)
    with patch.object(book, "MAX_BODY", 20):
        assert not hub.book_needs_write(time.time())
        hub.book_add("B" * 64, "Mast")
        assert hub.book_needs_write(time.time())
        hub.book_last_write = 0
        assert await hub.book_flush() == "too-big"
    await _stop(hass, config_entry)


async def test_an_older_book_put_back_does_not_undo_a_removal(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await _settle(hass)
    old = broker.server_book()
    counter = hub.book_counter
    now = int(time.time())
    broker.peer_writes(doc({NODE: {"added": None, "removed": now + 5, "f": {}}}), counter + 1)
    await _settle(hass)
    assert not book.listed(hub.book_doc["nodes"][NODE])
    broker.peer_writes(old, counter)   # rightly signed, but from before the removal
    await _settle(hass)
    assert not book.listed(broker.server_book()["nodes"][NODE]), "the removal is written back"
    await _stop(hass, config_entry)


@pytest.mark.parametrize(("since", "state"), [
    (-1, "written"),    # the clock was ahead at the last write: not held
    (0, "waiting"),     # the same second
    (59, "waiting"),    # the last second of the minute
    (60, "written"),    # the minute is over
])
async def test_the_minute_between_writes_at_its_limits(hass, config_entry, mqtt_client, file_upload_ready, since, state):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await _settle(hass)
    hub.book_doc = book.merge(hub.book_doc, doc({SOLAR: {"added": 1796000000, "removed": None, "f": {}}}))
    now = time.time()
    hub.book_last_write = now - since
    assert await hub.book_flush(now) == state
    await _stop(hass, config_entry)


async def test_a_write_the_server_does_not_take_is_tried_again(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await _settle(hass)
    await _settle(hass)
    assert hub._book_timer is None   # else a timer from before would do the retry this test is about
    before, counter = broker.retained[hub.book_topic], hub.book_counter
    hub.book_doc = book.merge(hub.book_doc, doc({SOLAR: {"added": 1796000000, "removed": None, "f": {}}}))
    hub.book_last_write = 0.0   # the minute is over
    with patch.object(hub, "publish", return_value=False):
        assert await hub.book_flush() == "failed"
    # nothing counts as written: the counter stands, and the next minute's try carries the change
    assert broker.retained[hub.book_topic] == before and hub.book_counter == counter
    await _settle(hass)
    assert set(broker.server_book()["nodes"]) == {NODE, SOLAR}
    await _stop(hass, config_entry)


async def test_nothing_is_written_before_the_servers_book_is_read(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    hub.book_ready = False
    assert await hub.book_flush() == "not-ready" and broker.server_book() is None
    await _stop(hass, config_entry)


async def test_a_book_too_big_is_told_once_and_the_servers_copy_stays(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await _settle(hass)
    kept = broker.retained[hub.book_topic]
    # 300 listed nodes with random keys: 32 bytes each that do not compress, past the 5,886 that fit
    many = {secrets.token_hex(32).upper(): {"added": 1796000000, "removed": None, "f": {}} for _ in range(300)}
    hub.book_doc = book.merge(hub.book_doc, doc(many))
    assert not book.fits(hub.book_doc)
    hub.book_last_write = 0.0
    with patch("homeassistant.components.persistent_notification.async_create") as told:
        assert await hub.book_flush() == "too-big"
        assert await hub.book_flush() == "too-big"
    # Home Assistant replaces a notification that has the same id, so two tries still show the owner one message
    assert "too big" in told.call_args.args[1]
    assert {c.kwargs["notification_id"] for c in told.call_args_list} == {
        f"meshcore_homeassistant_{config_entry.entry_id}_book_too_big"}
    assert broker.retained[hub.book_topic] == kept
    await _stop(hass, config_entry)


async def test_a_foreign_book_or_junk_changes_nothing(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    broker.peer_writes(doc({SOLAR: {"added": 1, "removed": None, "f": {}}}), 2_000_000_000)
    await hass.async_block_till_done()
    before = json.loads(json.dumps(hub.book_doc))
    broker.deliver(hub.book_topic, book.seal_book(OTHER_SEED, doc({NODE: {"added": 1, "removed": None, "f": {}}}),
                                                  2_000_000_001))
    broker.deliver(hub.book_topic, "junk")
    await hass.async_block_till_done()
    assert hub.book_doc == before
    await _stop(hass, config_entry)


async def test_switching_it_off_clears_the_server_copy(hass, config_entry, mqtt_client, file_upload_ready):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    _alive(hub)
    await _settle(hass)
    assert broker.retained[hub.book_topic]
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "book"})
    assert result["step_id"] == "book"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_BOOK: False})
    assert result["step_id"] == "book_off" and broker.retained[hub.book_topic]  # asks first
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert broker.retained[hub.book_topic] == ""  # the empty retained message
    assert mqtt_client.unsubscribe.call_args.args[0] == hub.book_topic
    assert config_entry.options[CONF_BOOK] is False and config_entry.state is ConfigEntryState.LOADED
    off = config_entry.runtime_data
    assert off is not hub and not off.book_on
    mqtt_client.subscribe.reset_mock()
    off._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=False))
    await hass.async_block_till_done()
    assert off.book_topic not in [c.args[0] for c in mqtt_client.subscribe.call_args_list]
    mqtt_client.publish.side_effect = Broker(hass, off).publish
    _alive(off, sequence=8, version="lou-23")
    await _settle(hass)
    assert broker.retained[off.book_topic] == "" and await off.book_flush() == "off"
    await _stop(hass, config_entry)


async def test_a_new_key_writes_the_book_under_its_new_id(hass, mqtt_client, file_upload_ready, hass_storage):
    """After a key replacement the entry reloads with the new seed: the kept book is written on
    the new ID, where nothing was."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.meshcore_homeassistant.const import CONF_PUBLIC_KEY, CONF_SEED

    entry = MockConfigEntry(domain=DOMAIN, unique_id=keys.public_key_hex(OTHER_SEED),
                            data={CONF_SEED: OTHER_SEED, CONF_PUBLIC_KEY: keys.public_key_hex(OTHER_SEED)})
    entry.add_to_hass(hass)
    old_id = book.book_ids(OWNER_SEED)[0]
    kept = doc({SOLAR: {"added": 1795000000, "removed": None, "f": {"name": ["Meadow", 1795000000]}}}, by="ha")
    hass_storage[f"{DOMAIN}.{entry.entry_id}.book"] = {
        "version": 1, "key": f"{DOMAIN}.{entry.entry_id}.book",
        "data": {"doc": kept, "counter": 1796000000, "last_write": 0, "id": old_id, "notice": True},
    }
    hub, broker = await _start(hass, entry, mqtt_client)
    await _settle(hass)
    new_id = book.book_ids(OTHER_SEED)[0]
    assert hub.book_topic == "mcc/book/" + new_id != "mcc/book/" + old_id
    assert [t for t, _ in broker.books] == ["mcc/book/" + new_id]
    _, written = book.open_book(OTHER_SEED, new_id, broker.retained["mcc/book/" + new_id])
    assert written["nodes"][SOLAR]["f"]["name"] == ["Meadow", 1795000000]
    assert _device(hass, SOLAR).name == "Meadow"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_merged_book_is_kept_in_a_store(hass, config_entry, mqtt_client, file_upload_ready, hass_storage):
    hub, broker = await _start(hass, config_entry, mqtt_client)
    broker.peer_writes(doc({SOLAR: {"added": 1, "removed": None, "f": {"name": ["Meadow", 1]}}}), 1796000000)
    await _settle(hass, 5)
    data = hass_storage[f"{DOMAIN}.{config_entry.entry_id}.book"]["data"]
    assert data["doc"]["nodes"][SOLAR]["f"]["name"] == ["Meadow", 1] and data["counter"] >= 1796000000
    assert OWNER_SEED.lower() not in json.dumps(data).lower()
    await _stop(hass, config_entry)


async def test_an_old_message_of_a_removed_node_does_not_rename_it(hass, config_entry, mqtt_client, file_upload_ready):
    """A removed node is still listened to, in case the owner adds it back. An older message that comes late
    must not look like a rename, which the list would follow for a name that was the node's own; a later one is a rename."""
    entry = {"added": 1795000000, "removed": 1795000001, "f": {"name": ["New", 1795000000]}}
    hub, _broker = await _start(hass, config_entry, mqtt_client, (doc({NODE: entry}), 1796000000))

    async def name_after(sequence, name):
        _alive(hub, sequence=sequence, name=name)
        await hass.async_block_till_done()
        return hub.book_doc["nodes"][NODE]["f"]["name"][0]

    assert await name_after(9, "New") == "New"
    assert await name_after(5, "Old") == "New"
    assert await name_after(10, "Newer") == "Newer"


def test_the_hub_reads_only_its_exact_topic():
    hub = LouHub(None, "entry", OWNER_SEED, "00" * 32)
    assert hub.book_topic == VEC["keys"]["topic"] and "+" not in hub.book_topic


# A list no program writes, signed by the right key all the same. The same file and the same result are
# in mccontrol-cli, mccontrol-web and the Home Assistant integration: they share the list.
ODD = json.loads((pathlib.Path(__file__).parent / "book-odd.json").read_text(encoding="utf-8"))


def test_what_cannot_be_used_is_left_out_and_the_rest_is_read():
    payload = book.seal_body(OWNER_SEED, book.deflate(ODD["text"].encode()), 7)
    counter, doc = book.open_book(OWNER_SEED, book.book_ids(OWNER_SEED)[0], payload)
    assert counter == 7 and doc == ODD["want"]
    assert book.clean(doc) == doc
    first, other = "1" * 64, "A" * 64
    mine = {"v": 1, "at": 9, "by": "cli", "nodes": {k: {"added": 3, "f": {"name": ["Mine", 3]}} for k in (first, other)}}
    merged = book.merge(mine, doc)
    assert merged["nodes"][first] == mine["nodes"][first] and merged["nodes"][other]["f"]["name"] == ["Hill", 5]
    assert merged["at"] == 9 and book.prune(merged) == merged and book.clean(merged) == merged


@pytest.mark.parametrize("word", ["NaN", "Infinity", "-Infinity"])
def test_a_list_with_a_word_json_does_not_have_is_refused(word):
    payload = book.seal_body(OWNER_SEED, book.deflate(f'{{"nodes":{{}},"x":{word}}}'.encode()), 7)
    with pytest.raises(book.Refused) as exc:
        book.open_book(OWNER_SEED, book.book_ids(OWNER_SEED)[0], payload)
    assert exc.value.outcome == "bad-body"


def test_a_kept_list_does_not_run_into_a_number_without_an_end():
    assert book.clean({"nodes": {"1" * 64: {"added": 10 ** 400}, "2" * 64: {"added": 5, "x": 10 ** 400}}})["nodes"].keys() == {"2" * 64}


def test_a_kept_list_is_cleaned_when_it_is_loaded():
    """A list the server's cleaned copy always differs from would be written every minute."""
    hub = LouHub(None, "entry", OWNER_SEED, "00" * 32)
    hub.book_load({"doc": {"nodes": {"1" * 64: {"added": 5, "f": {"name": ["x", "now"]}}, "2" * 64: {"added": "5"}}}})
    assert hub.book_doc["nodes"] == {"1" * 64: {"added": 5, "f": {}}}


@pytest.mark.parametrize(("depth", "opens"), [(book.MAX_DEPTH, True), (book.MAX_DEPTH + 1, False), (5000, False)])
def test_a_list_nested_too_deep_is_refused_and_brackets_in_a_name_do_not_count(depth, opens):
    """Python gives up near 1,000 with an error of its own, which stopped the reader. `x` is one deep already."""
    text = '{"nodes":{},"name":"[[\\"%s","x":%s}' % ("[" * 40, "[" * (depth - 1) + "]" * (depth - 1))
    payload = book.seal_body(OWNER_SEED, book.deflate(text.encode()), 7)
    if opens:
        assert "x" in book.open_book(OWNER_SEED, book.book_ids(OWNER_SEED)[0], payload)[1]
    else:
        with pytest.raises(book.Refused) as refused:
            book.open_book(OWNER_SEED, book.book_ids(OWNER_SEED)[0], payload)
        assert refused.value.outcome == "bad-body"


def test_a_list_cut_to_size_elsewhere_by_another_program_is_not_written_again():
    many = {f"{secrets.token_hex(32).upper()}": {"added": 1, "removed": None if i < 120 else 1000 + i, "f": {}}
            for i in range(240)}
    mine = {"v": 1, "at": 5, "by": "cli", "nodes": many}
    server = dict(book.prune(mine), at=9, by="web")
    gone = sorted((k for k, e in server["nodes"].items() if not book.listed(e)), key=lambda k: many[k]["removed"])
    live = next(k for k in many if book.listed(many[k]))
    assert len(gone) > 1 and not book.differs(mine, server)
    shorter = {k: e for k, e in server["nodes"].items() if k != gone[0]}   # the other program kept one removal less
    assert not book.differs(mine, dict(server, nodes=shorter))
    assert book.differs(mine, dict(server, nodes={k: e for k, e in shorter.items() if k != live}))      # it lacks a node
    assert book.differs(mine, dict(server, nodes={**shorter, gone[0]: {"added": 1}}))         # it lists a removed one
    assert book.differs(mine, dict(server, nodes={**shorter, live: {"added": 1, "f": {"name": ["Old", 1]}}}))


def test_a_removal_the_server_has_not_heard_of_is_not_cut_away():
    """The oldest removal goes first, but not while the server still lists that node: the program that
    lists it would never hear of the removal, and the two would write over each other for ever."""
    many = {secrets.token_hex(32).upper(): {"added": 1, "removed": None if i < 120 else 1000 + i, "f": {}}
            for i in range(240)}
    mine = {"v": 1, "at": 5, "by": "cli", "nodes": many}
    oldest, other = sorted((k for k, e in many.items() if e["removed"]), key=lambda k: many[k]["removed"])[:2]
    server = {"v": 1, "at": 9, "by": "web", "nodes": {oldest: {"added": 1, "f": {}}, other: {"added": 1, "removed": 2}}}
    assert oldest not in book.prune(mine)["nodes"]
    out = book.prune(mine, server)
    assert book.fits(out) and oldest in out["nodes"] and other not in out["nodes"]
    # Many removed at once: as many as fit are told, the newest first, and the list is not too big.
    listing = dict(server, nodes={k: {"added": 1} for k in many})
    told = [e["removed"] for e in book.prune(mine, listing)["nodes"].values() if not book.listed(e)]
    assert told and min(told) == 1000 + 240 - len(told)
    # No room for even one of them: nothing is written, else the other program puts all back for ever.
    full = {k: dict(e, removed=None) for k, e in many.items()}
    kept = list(full)
    while not book.fits(dict(mine, nodes={k: full[k] for k in kept})):
        kept.pop()
    crowded = dict(mine, nodes={**{k: full[k] for k in kept}, **{k: many[k] for k in many if k not in kept}})
    with pytest.raises(book.TooBig):
        book.prune(crowded, listing)
    assert not any(e["removed"] for e in book.prune(crowded, None)["nodes"].values())  # nobody lists them: cut


@pytest.mark.parametrize("text", ['"' + '\\"' * 150_000, '"' + '\\"' * 150_000 + "\\", "[" * 40 + '"]]'])
def test_a_text_without_its_last_quote_is_looked_through_once(text):
    """Looked for again from every quote, 300,000 characters took minutes. The time is the test's own."""
    began = time.monotonic()
    assert book._too_deep(text) is text.startswith("[")
    assert time.monotonic() - began < 5


def test_a_list_that_fits_is_compared_whole():
    mine = {"v": 1, "at": 5, "by": "cli", "nodes": {"A" * 64: {"added": 1, "removed": 2}}}
    assert not book.differs(mine, dict(mine, at=9, by="web"))
    assert book.differs(mine, dict(mine, nodes={}))         # a removal the server has not heard of
