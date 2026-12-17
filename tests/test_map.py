"""The map card's data (W-70): the regions from the owner's nodes, the Beacon fetch and its
parsing (a saved answer of beacon.meshcoresverige.se, no network), a node's marker state, and the
websocket command the card reads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path

import pytest

from custom_components.meshcore_homeassistant import beacon_map
from custom_components.meshcore_homeassistant.beacon_map import (
    ALERT,
    OK,
    UNKNOWN,
    WARN,
    BeaconCache,
    iatas_for_region,
    map_model,
    node_state,
    parse_regions,
    parse_rows,
    regions_for,
)
from custom_components.meshcore_homeassistant.const import SOURCE_ALIVE, SOURCE_ANNOUNCE
from custom_components.meshcore_homeassistant.control import ANSWERED, NO_ANSWER, REFUSED, CommandResult
from custom_components.meshcore_homeassistant.hub import Catcher, NodeState

# Made-up nodes in the shape of a real answer from Beacon.
SAMPLE = json.loads((Path(__file__).parent / "fixtures" / "beacon-nodes-jkg.json").read_text())
PROVNAS = "3CF80A50062799674DA44E14A175AC26362D15AFD2587F6DB40D82AFFAA88A40"
SECOND = next(i["publicKey"].upper() for i in SAMPLE["items"] if i["name"] == "SE-JKP-Provnäs-2")
NOWHERE = "AB" * 32  # a node Beacon does not know
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
URL = "https://beacon.meshcoresverige.se/api/v1/nodes"


def node(key, source=SOURCE_ALIVE, region="se-jkp", heard=NOW, battery=3900, catcher=None, name=""):
    return NodeState(
        key=key, source=source, name=name or key[:8], version="lou-21", boot=1, sequence=1, uptime=60,
        clock=0, battery_mv=battery, last_heard=heard, catcher=catcher,
        extra={"region": region} if source == SOURCE_ALIVE else {},
    )


class FakeHub:
    def __init__(self, nodes, options=None, last=None):
        self.nodes = {n.key: n for n in nodes}
        self.options = options or {}
        self.last_command = last or {}


def result(outcome, sent=True, code=None, key=PROVNAS):
    return CommandResult(node=key, command="ver", time=NOW, outcome=outcome, sent=sent, code=code)


# -- regions ---------------------------------------------------------------------------------


def test_a_region_scope_names_its_iata_codes():
    assert iatas_for_region("se-jkp") == ["JKG"]
    assert iatas_for_region("SE-JKP") == ["JKG"]
    assert iatas_for_region("se-jkp-mul") == ["JKG"]  # a scope under the county's
    assert iatas_for_region("se05") == ["LPI"]
    assert iatas_for_region("lpi") == ["LPI"]  # an IATA code as it is
    assert iatas_for_region("") == iatas_for_region(None) == iatas_for_region("se-nowhere") == []


def test_the_option_takes_three_letter_codes_only():
    assert parse_regions("jkg, LPI;  got x JKG toolong") == ["GOT", "JKG", "LPI"]
    assert parse_regions("") == parse_regions(None) == []


def test_regions_from_the_nodes_the_catchers_and_the_option():
    wifi = node(PROVNAS, region="se-jkp")
    caught = node(SECOND, source=SOURCE_ANNOUNCE, catcher=Catcher(key=PROVNAS, name="", snr=5, hops=1))
    lone = node(NOWHERE, source=SOURCE_ANNOUNCE)  # caught by someone else's Observer: no region
    assert regions_for([FakeHub([wifi, caught, lone])]) == ["JKG"]
    assert regions_for([FakeHub([caught, lone])]) == []
    assert regions_for([FakeHub([lone], {"map_regions": "LPI, VXO"}), FakeHub([wifi])]) == ["JKG", "LPI", "VXO"]


# -- Beacon's answer -------------------------------------------------------------------------


def test_the_saved_answer_parses():
    rows = parse_rows(SAMPLE)
    assert len(rows) == len(SAMPLE["items"]) == 83
    provnas = next(r for r in rows if r["key"] == PROVNAS)
    assert provnas["name"] == "SE-JKP-Provnäs-1" and provnas["lat"] == 58.2265 and provnas["lng"] == 14.7183
    assert len(provnas["neighbours"]) == 26 and not provnas["companion"]
    assert sum(r["companion"] for r in rows) == 23
    assert sum(beacon_map.placed(r) for r in rows) == 66


@pytest.mark.parametrize("junk", [None, [], "text", {"items": None}, {"items": [1, {"id": "x"}, {"publicKey": "AB"}]}])
def test_junk_parses_to_nothing(junk):
    assert parse_rows(junk) == []


async def test_one_fetch_per_region_per_15_minutes(hass, aioclient_mock, monkeypatch):
    aioclient_mock.get(URL, json=SAMPLE)
    clock = [1000.0]
    monkeypatch.setattr(beacon_map.time, "monotonic", lambda: clock[0])
    cache = BeaconCache(hass)
    await cache.refresh(["JKG"])
    await cache.refresh(["JKG"])
    assert aioclient_mock.call_count == 1
    method, url, *_ = aioclient_mock.mock_calls[0]
    assert url.host == "beacon.meshcoresverige.se"
    assert dict(url.query) == {"iatas": "JKG", "neighbors": "true", "limit": "1000"}
    assert len(cache.rows_for(["JKG"])) == 83
    clock[0] += 14 * 60
    await cache.refresh(["JKG"])
    assert aioclient_mock.call_count == 1
    clock[0] += 60
    await cache.refresh(["JKG", "LPI"])
    assert aioclient_mock.call_count == 3  # JKG again, LPI the first time


async def test_a_failed_fetch_is_quiet_counts_as_a_try_and_keeps_the_last_answer(hass, aioclient_mock, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(beacon_map.time, "monotonic", lambda: clock[0])
    cache = BeaconCache(hass)
    aioclient_mock.get(URL, status=503)
    await cache.refresh(["JKG"])
    assert cache.rows == {} and aioclient_mock.call_count == 1
    await cache.refresh(["JKG"])
    assert aioclient_mock.call_count == 1  # not again within 15 minutes
    aioclient_mock.clear_requests()
    aioclient_mock.get(URL, json=SAMPLE)
    clock[0] += 15 * 60
    await cache.refresh(["JKG"])
    assert len(cache.rows["JKG"]) == 83
    for failure in ({"exc": TimeoutError()}, {"text": "not json"}):
        aioclient_mock.clear_requests()
        aioclient_mock.get(URL, **failure)
        clock[0] += 15 * 60
        await cache.refresh(["JKG"])
        assert len(cache.rows["JKG"]) == 83  # the last good answer stays


# -- a marker's state ------------------------------------------------------------------------


def test_marker_state_follows_mccontrol():
    assert node_state(node(PROVNAS), None, NOW) == OK
    assert node_state(node(PROVNAS, heard=None), None, NOW) == UNKNOWN
    assert node_state(node(PROVNAS, heard=None), result(ANSWERED, code=0), NOW) == OK
    assert node_state(node(PROVNAS, heard=NOW - timedelta(hours=25)), None, NOW) == WARN
    assert node_state(node(PROVNAS, battery=3499), None, NOW) == WARN
    assert node_state(node(PROVNAS, battery=None), None, NOW) == OK
    assert node_state(node(PROVNAS), result(NO_ANSWER), NOW) == WARN
    assert node_state(node(PROVNAS, heard=None), result(NO_ANSWER), NOW) == UNKNOWN  # nothing to compare with
    assert node_state(node(PROVNAS), result(REFUSED, code=3), NOW) == ALERT
    assert node_state(node(PROVNAS), result(REFUSED, sent=False), NOW) == OK  # the deny list here, not the node
    mesh = node(SECOND, source=SOURCE_ANNOUNCE, heard=NOW - timedelta(hours=30))
    assert node_state(mesh, None, NOW) == OK  # announces 12-23 h apart: 30 h is not silent
    assert node_state(node(SECOND, source=SOURCE_ANNOUNCE, heard=NOW - timedelta(hours=49)), None, NOW) == WARN


# -- what the card draws ---------------------------------------------------------------------


def test_the_model_places_mine_others_and_links(hass):
    rows = parse_rows(SAMPLE)
    hub = FakeHub([node(PROVNAS, name="Provnas"), node(NOWHERE, name="Away")], last={PROVNAS: result(REFUSED, code=3)})
    model = map_model(hass, [hub], rows, NOW)
    by_key = {m["key"]: m for m in model["mine"]}
    assert by_key[PROVNAS] | {"entity_id": None} == {
        "key": PROVNAS, "name": "Provnas", "state": ALERT, "lat": 58.2265, "lng": 14.7183, "entity_id": None,
    }
    assert by_key[NOWHERE]["lat"] is None and by_key[NOWHERE]["state"] == OK
    assert len(model["links"]) == 24  # Provnas's neighbours with a position in the answer
    assert all(link[0] == [14.7183, 58.2265] for link in model["links"])
    names = {o["name"] for o in model["others"]}
    assert "SE-JKP-Provnäs-1" not in names  # mine is not an other
    assert len(model["others"]) == sum(1 for r in rows if beacon_map.placed(r) and not r["companion"]) - 1


def test_two_own_nodes_that_are_neighbours_share_one_link(hass):
    rows = parse_rows(SAMPLE)
    model = map_model(hass, [FakeHub([node(PROVNAS), node(SECOND)])], rows, NOW)
    pairs = [tuple(sorted(map(tuple, link))) for link in model["links"]]
    assert len(pairs) == len(set(pairs))


# -- the websocket command -------------------------------------------------------------------
# Called as Home Assistant's websocket layer calls it, with a stand-in connection: the test
# client would open a local socket, which the no_network fixture refuses.


async def ask(hass, msg_id=1):
    from unittest.mock import MagicMock

    from custom_components.meshcore_homeassistant.map_card import ws_map

    connection = MagicMock(name="connection")
    ws_map(hass, connection, {"id": msg_id, "type": "meshcore_homeassistant/map"})
    await hass.async_block_till_done()
    connection.send_error.assert_not_called()
    (sent_id, data), _ = connection.send_result.call_args
    assert sent_id == msg_id
    return json.loads(json.dumps(data))  # what goes on the wire


async def test_the_command_is_registered(hass, config_entry, mqtt_client, file_upload_ready):
    from homeassistant.components.websocket_api import DOMAIN as WS

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    assert "meshcore_homeassistant/map" in hass.data[WS]


async def test_the_websocket_command_serves_the_card(
    hass, config_entry, mqtt_client, file_upload_ready, aioclient_mock
):
    aioclient_mock.get(URL, json=SAMPLE)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    hub = config_entry.runtime_data
    hub.apply(node(PROVNAS, name="SE-JKP-Provnas", heard=datetime.now(UTC)))  # the card judges against the real clock
    await hass.async_block_till_done()
    data = await ask(hass)
    assert data["available"] and data["regions"] == ["JKG"] and data["fetched"]
    (mine,) = data["mine"]
    assert mine["key"] == PROVNAS and mine["state"] == OK and mine["lat"] == 58.2265
    assert mine["entity_id"] == "sensor.se_jkp_provnas_last_heard"
    assert len(data["links"]) == 24 and data["others"]
    await ask(hass, 2)
    assert aioclient_mock.call_count == 1  # served from the cache


async def test_the_websocket_command_without_beacon_says_not_available(
    hass, config_entry, mqtt_client, file_upload_ready, aioclient_mock
):
    aioclient_mock.get(URL, status=500)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    config_entry.runtime_data.apply(node(PROVNAS))
    await hass.async_block_till_done()
    data = await ask(hass)
    assert data["available"] is False and data["fetched"] is None
    assert data["mine"][0]["lat"] is None and data["links"] == [] and data["others"] == []


# -- the card's files and its registration ---------------------------------------------------

FRONTEND = Path(__file__).parent.parent / "custom_components" / "meshcore_homeassistant" / "frontend"
MAPLIBRE = {  # mccontrol-web web/vendor/maplibre-gl/, the regional template's copy, byte for byte
    "LICENSE.txt": "ee5fc05a0677eaf69601d2c7db0d9ecd6cc27c3abc1d0733bc9ed34707cf8ef2",
    "maplibre-gl.css": "a90798a1953017790e590f7e1bd35ff103a8a4263972cb47290b78adf86f8c20",
    "maplibre-gl.mjs": "fbbdf8ddd9a48e49059a4be6795a4f214a711314bb5809f72d3730b48e7897e3",
    "maplibre-gl-worker.mjs": "0bf06492bdb7ba3d4132b78e435621bfba60d5250967991c02b1a73affea8cd5",
}


def test_maplibre_is_the_vendored_copy_unchanged():
    import hashlib

    got = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (FRONTEND / "maplibre-gl").iterdir()}
    assert got == MAPLIBRE


async def test_the_card_is_served_and_added_to_every_page(hass):
    from unittest.mock import AsyncMock, MagicMock

    from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL

    from custom_components.meshcore_homeassistant.map_card import async_register_card

    hass.http = MagicMock(async_register_static_paths=AsyncMock())
    hass.config.components.add("frontend")
    hass.data[DATA_EXTRA_MODULE_URL] = set()
    await async_register_card(hass, "0.3.0-beta.1")
    ((static,),) = hass.http.async_register_static_paths.call_args.args
    assert static.url_path == "/meshcore_homeassistant/frontend" and Path(static.path) == FRONTEND
    assert hass.data[DATA_EXTRA_MODULE_URL] == {"/meshcore_homeassistant/frontend/meshcore-map-card.js?v=0.3.0-beta.1"}
    assert (FRONTEND / "meshcore-map-card.js").read_text().count("customElements.define('meshcore-map-card'") == 1
