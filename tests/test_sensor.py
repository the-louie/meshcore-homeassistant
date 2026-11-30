"""Entities: one device per owned node, made when its first message opens, also later."""

from __future__ import annotations

from types import SimpleNamespace

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.meshcore_homeassistant.const import CONF_CHEMISTRY, DOMAIN

from .conftest import OWNER_SEED
from .sealing import alive_payload, announce_entry
from .test_hub import ALIVE, ANNOUNCE, NODE, OTHER_OWNER_SEED, SOLAR, SOLAR_SEED, STRANGER_OBSERVER, catcher


def _msg(topic, payload, retain=True):
    return SimpleNamespace(topic=topic, payload=payload.encode(), retain=retain)


async def _setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


async def _deliver(hass, hub, *msgs):
    for m in msgs:
        await hass.async_add_executor_job(hub._on_message, None, None, m)
    await hass.async_block_till_done()


def _entity(hass, key, what, platform="sensor"):
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{key}_{what}")


async def test_a_mesh_only_node_found_in_the_store(hass, config_entry, mqtt_client, file_upload_ready):
    hub = await _setup(hass, config_entry)
    entry = announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE, [catcher(STRANGER_OBSERVER, 1795003700, -22, 2)])
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", entry))

    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, SOLAR)})
    assert device.name == "SE-JKP-Solar" and device.sw_version == "lou-21-arrc"
    assert device.model == "lou node without Wi-Fi"

    volts = hass.states.get(_entity(hass, SOLAR, "battery_voltage"))
    assert volts.state == "3.987" and volts.attributes["unit_of_measurement"] == "V"
    assert volts.attributes["device_class"] == "voltage" and volts.attributes["state_class"] == "measurement"
    pc = hass.states.get(_entity(hass, SOLAR, "battery"))
    assert pc.state == "76" and pc.attributes["device_class"] == "battery"  # Li-ion by default
    up = hass.states.get(_entity(hass, SOLAR, "uptime"))
    assert up.attributes["device_class"] == "duration" and float(up.state) == 1.0  # one day, shown in days
    assert hass.states.get(_entity(hass, SOLAR, "firmware")).state == "lou-21-arrc"
    heard = hass.states.get(_entity(hass, SOLAR, "last_heard"))
    assert heard.attributes["device_class"] == "timestamp" and heard.state.startswith("2026-11-18T")
    obs = hass.states.get(_entity(hass, SOLAR, "observer"))
    assert obs.state == STRANGER_OBSERVER[:8] and obs.attributes["observer_key"] == STRANGER_OBSERVER
    snr = hass.states.get(_entity(hass, SOLAR, "snr"))
    assert float(snr.state) == -5.5 and snr.attributes["unit_of_measurement"] == "dB"
    assert hass.states.get(_entity(hass, SOLAR, "hops")).state == "2"
    assert hass.states.get(_entity(hass, SOLAR, "clock_set", "binary_sensor")).state == STATE_ON
    assert volts.entity_id == "sensor.se_jkp_solar_battery_voltage"


async def test_a_wifi_node_from_its_alive(hass, config_entry, mqtt_client, file_upload_ready):
    hub = await _setup(hass, config_entry)
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, clock=0))))
    assert hass.states.get(_entity(hass, NODE, "battery_voltage")).state == STATE_UNKNOWN
    assert hass.states.get(_entity(hass, NODE, "battery")).state == STATE_UNKNOWN
    assert hass.states.get(_entity(hass, NODE, "clock_set", "binary_sensor")).state == STATE_OFF
    assert _entity(hass, NODE, "observer") is None and _entity(hass, NODE, "snr") is None
    assert dr.async_get(hass).async_get_device(identifiers={(DOMAIN, NODE)}).model == "lou node with Wi-Fi"


async def test_a_lou21_wifi_node_shows_the_battery_from_its_alive(hass, config_entry, mqtt_client, file_upload_ready):
    hub = await _setup(hass, config_entry)
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, battery_mv=3920))))
    assert hass.states.get(_entity(hass, NODE, "battery_voltage")).state == "3.92"
    assert hass.states.get(_entity(hass, NODE, "battery")).state not in (STATE_UNKNOWN, None)


async def test_others_nodes_make_no_device_and_later_ones_appear(hass, config_entry, mqtt_client, file_upload_ready):
    hub = await _setup(hass, config_entry)
    await _deliver(
        hass,
        hub,
        _msg(f"mcc/alive/{NODE}", alive_payload(OTHER_OWNER_SEED, NODE, ALIVE)),
        _msg(f"mcc/node/{SOLAR}", announce_entry(OTHER_OWNER_SEED, SOLAR_SEED, ANNOUNCE)),
    )
    assert not dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, ALIVE), retain=False))
    assert len(dr.async_entries_for_config_entry(dr.async_get(hass), config_entry.entry_id)) == 1


async def test_a_newer_message_updates_the_entities_and_the_device(hass, config_entry, mqtt_client, file_upload_ready):
    hub = await _setup(hass, config_entry)
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE)))
    newer = dict(ANNOUNCE, sequence=3, battery_mv=3700, version="lou-21")
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, newer)))
    assert hass.states.get(_entity(hass, SOLAR, "battery_voltage")).state == "3.7"
    assert hass.states.get(_entity(hass, SOLAR, "battery")).state == "12"
    assert dr.async_get(hass).async_get_device(identifiers={(DOMAIN, SOLAR)}).sw_version == "lou-21"
    stale = dict(ANNOUNCE, sequence=1, battery_mv=4200)
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, stale)))
    assert hass.states.get(_entity(hass, SOLAR, "battery_voltage")).state == "3.7"


async def test_chemistry_per_node(hass, config_entry, mqtt_client, file_upload_ready):
    hass.config_entries.async_update_entry(config_entry, options={CONF_CHEMISTRY: {SOLAR: "lifepo4"}})
    hub = await _setup(hass, config_entry)
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, dict(ANNOUNCE, battery_mv=3300))))
    assert hass.states.get(_entity(hass, SOLAR, "battery")).state == "70"


async def test_none_removes_the_percentage_but_keeps_the_voltage(hass, config_entry, mqtt_client, file_upload_ready):
    hub = await _setup(hass, config_entry)
    payload = announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE)
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", payload))
    assert _entity(hass, SOLAR, "battery") is not None
    hass.config_entries.async_update_entry(config_entry, options={CONF_CHEMISTRY: {SOLAR: "none"}})
    await hass.async_block_till_done()  # the update listener reloads the entry
    hub = config_entry.runtime_data
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", payload))
    assert _entity(hass, SOLAR, "battery") is None
    assert hass.states.get(_entity(hass, SOLAR, "battery_voltage")).state == "3.987"


async def test_unload_closes_the_connection(hass, config_entry, mqtt_client, file_upload_ready):
    await _setup(hass, config_entry)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    mqtt_client.disconnect.assert_called()
    assert not mqtt_client.publish.called


async def test_the_login_key_survives_a_reload(hass, config_entry, mqtt_client, file_upload_ready):
    await _setup(hass, config_entry)
    first = mqtt_client.username_pw_set.call_args.args[0]
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert mqtt_client.username_pw_set.call_args.args[0] == first
