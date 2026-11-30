"""meshcore-homeassistant: the battery and state of a MeshCore lou node owner's nodes, and
remote control of those with Wi-Fi.

Reads the sealed alive messages and the shared node store on the lou command broker, opens
those sealed to the owner's command key, and makes a device of each node. A node with Wi-Fi
can be commanded over the broker (buttons, a relay switch, the `send_command` action): each
command is checked against the deny list, signed and sealed with the owner's key, and sent to
that node alone. Nothing here transmits on the mesh by itself.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .const import CONF_OLD_KEYS, CONF_SEED, DOMAIN
from .beacon_map import REFRESH, beacon_cache, regions_for
from .control import Commander
from .hub import LouHub, login_seed
from .map_card import async_register_card, async_register_websocket
from .rekey import sweep_backups
from .services import async_setup_services

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SELECT, Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type LouConfigEntry = ConfigEntry[LouHub]


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    async_setup_services(hass)
    async_register_websocket(hass)
    integration = await async_get_integration(hass, DOMAIN)
    await async_register_card(hass, str(integration.version or "0"))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LouConfigEntry) -> bool:
    hub = LouHub(
        hass,
        entry.entry_id,
        entry.data[CONF_SEED],
        login_seed(hass, entry.entry_id),
        old_keys=entry.data.get(CONF_OLD_KEYS),
    )
    hub.commander = Commander(hass, hub, entry.entry_id)
    hub.options = dict(entry.options)

    @callback
    def _old_keys_changed() -> None:
        """A replaced key gained or lost a node, or was dropped: keep the entry in step."""
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_OLD_KEYS: hub.old_keys()})

    hub.on_old_keys_changed = _old_keys_changed
    entry.runtime_data = hub
    await hass.async_add_executor_job(sweep_backups, hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await hub.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    async def _refresh_map(_now=None) -> None:
        """Beacon's positions for the map card, every 15 minutes (once per region, shared)."""
        await beacon_cache(hass).refresh(regions_for([hub]))

    entry.async_on_unload(async_track_time_interval(hass, _refresh_map, REFRESH, name=f"{DOMAIN} map"))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LouConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded


async def _async_options_updated(hass: HomeAssistant, entry: LouConfigEntry) -> None:
    """A node's battery chemistry changed: reload, so its percentage entity comes or goes. A
    change to the data alone (a replaced key's nodes) needs none."""
    if dict(entry.options) != getattr(entry.runtime_data, "options", None):
        await hass.config_entries.async_reload(entry.entry_id)
