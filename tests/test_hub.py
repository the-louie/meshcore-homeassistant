"""The hub: what a message gives, which is newer, and that it only ever reads."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from custom_components.meshcore_homeassistant.const import BROKER_HOST, BROKER_PORT, SOURCE_ALIVE, SOURCE_ANNOUNCE
from custom_components.meshcore_homeassistant.hub import LouHub, best_catcher
from custom_components.meshcore_homeassistant.lou import book, keys

from .conftest import OWNER_SEED
from .sealing import alive_payload, announce_entry

NODE_SEED = "A0A1A2A3A4A5A6A7A8A9AAABACADAEAFB0B1B2B3B4B5B6B7B8B9BABBBCBDBEBF"
NODE = keys.public_key_hex(NODE_SEED)
SOLAR_SEED = "C0C1C2C3C4C5C6C7C8C9CACBCCCDCECFD0D1D2D3D4D5D6D7D8D9DADBDCDDDEDF"
SOLAR = keys.public_key_hex(SOLAR_SEED)
OTHER_OWNER_SEED = "3132333435363738393A3B3C3D3E3F404142434445464748494A4B4C4D4E4F50"
STRANGER_OBSERVER = "AB" * 32
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

ALIVE = {
    "boot": 3, "sequence": 5, "uptime": 3600, "clock": 1795000000, "last_counter": 7, "interval": 900,
    "flags": 0x0A, "mesh": 2, "fingerprint": "ED54A59F", "via": 0, "version": "lou-21-rc",
    "region": "se-jkp", "name": "SE-JKP-LOUTEST",
}
ANNOUNCE = {
    "boot": 7, "sequence": 2, "uptime": 86400, "clock": 1795003600, "last_counter": 12, "flags": 0x08,
    "battery_mv": 3987, "version": "lou-21-arrc", "name": "SE-JKP-Solar",
}


def catcher(key, arrival, snr, hops, via=2, lst=0):
    return {"key": key, "arrival": arrival, "snr": snr, "hops": hops, "via": via, "list": lst}


def hub(hass=None):
    return LouHub(hass, "entry", OWNER_SEED, "00" * 32)


def test_an_alive_of_ours_gives_the_node():
    n = hub().read(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, ALIVE).encode(), True, NOW)
    assert n.key == NODE and n.source == SOURCE_ALIVE
    assert (n.name, n.version, n.uptime, n.boot, n.sequence) == ("SE-JKP-LOUTEST", "lou-21-rc", 3600, 3, 5)
    assert n.battery_mv is None  # a node before lou-21 leaves the battery byte 0
    assert n.clock_set and n.last_heard == datetime.fromtimestamp(1795000000, UTC)
    assert n.catcher is None


def test_a_lou21_alive_carries_the_battery():
    n = hub().read(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, battery_mv=3920)).encode(), True, NOW)
    assert n.battery_mv == 3920


def test_an_alive_without_a_clock_is_heard_now_live_and_unknown_retained():
    payload = alive_payload(OWNER_SEED, NODE, dict(ALIVE, clock=0, flags=0x02)).encode()
    live = hub().read(f"mcc/alive/{NODE}", payload, False, NOW)
    assert not live.clock_set and live.last_heard == NOW
    assert hub().read(f"mcc/alive/{NODE}", payload, True, NOW).last_heard is None


def test_someone_elses_alive_the_will_and_junk_give_nothing():
    h = hub()
    assert h.read(f"mcc/alive/{NODE}", alive_payload(OTHER_OWNER_SEED, NODE, ALIVE).encode(), True) is None
    assert h.read(f"mcc/alive/{NODE}", b"", True) is None
    assert h.read(f"mcc/alive/{NODE}", b"junk", True) is None
    assert h.read(f"mcc/alive/{SOLAR}", alive_payload(OWNER_SEED, NODE, ALIVE).encode(), True) is None
    assert h.read("mcc/cmd/" + NODE, alive_payload(OWNER_SEED, NODE, ALIVE).encode(), True) is None


def test_a_store_entry_of_ours_gives_the_node_with_its_observer():
    entry = announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE, [
        catcher(STRANGER_OBSERVER, 1795003700, -22, 2),
        catcher("CD" * 32, 1795003710, 30, 3),
        catcher("EF" * 32, 1795000000, 40, 0, via=0, lst=1),  # the previous announce's
    ])
    n = hub().read(f"mcc/node/{SOLAR}", entry.encode(), True, NOW)
    assert n.source == SOURCE_ANNOUNCE and n.key == SOLAR
    assert (n.name, n.version, n.battery_mv, n.uptime) == ("SE-JKP-Solar", "lou-21-arrc", 3987, 86400)
    assert n.last_heard == datetime.fromtimestamp(1795003710, UTC)  # the newest arrival, current list
    assert n.catcher.key == STRANGER_OBSERVER and n.catcher.hops == 2 and n.catcher.snr == -5.5
    assert n.catcher.name == STRANGER_OBSERVER[:8]


def test_the_owners_own_observer_comes_first_and_is_named(hass):
    h = hub(hass)
    h.nodes[NODE] = h.read(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, ALIVE).encode(), True)
    entry = announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE, [
        catcher(STRANGER_OBSERVER, 1795003700, 40, 0, via=0),
        catcher(NODE, 1795003701, -40, 4),
    ])
    n = h.read(f"mcc/node/{SOLAR}", entry.encode(), True, NOW)
    assert n.catcher.key == NODE and n.catcher.name == "SE-JKP-LOUTEST"


def test_best_catcher_order():
    rows = [catcher("A" * 64, 5, -10, 2), catcher("B" * 64, 6, 20, 2), catcher("C" * 64, 7, -40, 1),
            catcher("D" * 64, 8, -40, 5, via=0)]
    assert best_catcher(rows, {})["key"] == "D" * 64  # a zero-hop state packet: no hops
    assert best_catcher(rows[:3], {})["key"] == "C" * 64
    assert best_catcher(rows[:2], {})["key"] == "B" * 64
    assert best_catcher(rows[:2], {"A" * 64: "mine"})["key"] == "A" * 64
    assert best_catcher([], {}) is None


def test_someone_elses_store_entry_is_not_shown():
    h = hub()
    entry = announce_entry(OTHER_OWNER_SEED, SOLAR_SEED, ANNOUNCE, [catcher(STRANGER_OBSERVER, 1, 0, 1)])
    assert h.read(f"mcc/node/{SOLAR}", entry.encode(), True) is None
    mine = announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE)
    assert h.read(f"mcc/node/{NODE}", mine.encode(), True) is None  # under another node's topic


def test_a_store_entry_already_tried_is_not_opened_again():
    h = hub()
    entry = announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE).encode()
    assert h.read(f"mcc/node/{SOLAR}", entry, True) is not None
    assert h.read(f"mcc/node/{SOLAR}", entry, True) is None


def test_no_battery_reading_is_none():
    entry = announce_entry(OWNER_SEED, SOLAR_SEED, dict(ANNOUNCE, battery_mv=0, clock=0))
    n = hub().read(f"mcc/node/{SOLAR}", entry.encode(), True)
    assert n.battery_mv is None and not n.clock_set and n.last_heard is None


async def test_newer_replaces_older_and_alive_wins_over_announce(hass):
    h = hub(hass)
    newer = h.read(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, sequence=9)).encode(), True)
    older = h.read(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, sequence=8)).encode(), True)
    h.apply(newer)
    h.apply(older)
    assert h.nodes[NODE].sequence == 9
    # a live one without a clock keeps the last known time rather than none
    unclocked = h.read(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, sequence=10, clock=0)).encode(), True)
    h.apply(unclocked)
    assert h.nodes[NODE].sequence == 10 and h.nodes[NODE].last_heard == newer.last_heard
    # the same node's key in the store: the alive is the better source
    h._seen_entries.clear()
    store = announce_entry(OWNER_SEED, NODE_SEED, dict(ANNOUNCE, boot=99))
    h.apply(h.read(f"mcc/node/{NODE}", store.encode(), True))
    assert h.nodes[NODE].source == SOURCE_ALIVE


async def test_the_client_subscribes_and_publishes_nothing_by_itself(hass, mqtt_client):
    """The connection subscribes to the two reading filters and its own reply topic, and
    publishes nothing unasked, with a token made from the throwaway login key, never the owner's."""
    login = "11" * 32
    h = LouHub(hass, "entry", OWNER_SEED, login)
    await h.async_start()
    mqtt_client.connect_async.assert_called_once_with(BROKER_HOST, BROKER_PORT, keepalive=60)
    user, password = mqtt_client.username_pw_set.call_args.args
    assert user == "v1_" + keys.public_key_hex(login)
    assert keys.public_key_hex(OWNER_SEED) not in user + password
    h._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=False))
    topics = [c.args[0] for c in mqtt_client.subscribe.call_args_list]
    assert topics == ["mcc/alive/+", "mcc/node/+", h.reply_topic, h.book_topic]  # the exact book topic, never +
    assert h.book_topic == "mcc/book/" + book.book_ids(OWNER_SEED)[0]
    assert h.reply_topic.startswith("mcc/r/") and len(h.reply_topic) == 6 + 32
    assert h.connected
    h._on_pre_connect(mqtt_client, None)  # a reconnect gets a fresh token
    assert mqtt_client.username_pw_set.call_count == 2
    await h.async_stop()
    assert not mqtt_client.publish.called
    assert not mqtt_client.will_set.called
    mqtt_client.loop_stop.assert_called_once()


async def test_a_refused_login_subscribes_to_nothing(hass, mqtt_client):
    h = LouHub(hass, "entry", OWNER_SEED, "11" * 32)
    h._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=True))
    assert not mqtt_client.subscribe.called


async def test_a_message_from_the_mqtt_thread_reaches_the_loop(hass):
    h = hub(hass)
    msg = SimpleNamespace(topic=f"mcc/alive/{NODE}", payload=alive_payload(OWNER_SEED, NODE, ALIVE).encode(), retain=True)
    await hass.async_add_executor_job(h._on_message, None, None, msg)
    await hass.async_block_till_done()
    assert NODE in h.nodes
    bad = SimpleNamespace(topic=f"mcc/node/{SOLAR}", payload=None, retain=True)
    h._on_message(None, None, bad)  # no exception escapes
