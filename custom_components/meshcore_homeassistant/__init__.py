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
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import CONF_SEED, DOMAIN
from .control import Commander
from .hub import LouHub, login_seed
from .services import async_setup_services

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SENSOR, Platform.SWITCH]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type LouConfigEntry = ConfigEntry[LouHub]


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LouConfigEntry) -> bool:
    hub = LouHub(hass, entry.entry_id, entry.data[CONF_SEED], login_seed(hass, entry.entry_id))
    hub.commander = Commander(hass, hub, entry.entry_id, entry.data[CONF_SEED])
    entry.runtime_data = hub
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await hub.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LouConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded


async def _async_options_updated(hass: HomeAssistant, entry: LouConfigEntry) -> None:
    """A node's battery chemistry changed: reload, so its percentage entity comes or goes."""
    await hass.config_entries.async_reload(entry.entry_id)
