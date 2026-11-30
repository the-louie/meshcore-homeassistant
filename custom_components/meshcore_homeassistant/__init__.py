"""meshcore-homeassistant: the battery and state of a MeshCore lou node owner's nodes.

Reads the sealed alive messages and the shared node store on the lou command broker, opens
those sealed to the owner's command key, and makes a device of each node. Read-only: it
never publishes, never commands a node, never transmits.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import CONF_SEED
from .hub import LouHub, login_seed

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]

type LouConfigEntry = ConfigEntry[LouHub]


async def async_setup_entry(hass: HomeAssistant, entry: LouConfigEntry) -> bool:
    hub = LouHub(hass, entry.entry_id, entry.data[CONF_SEED], login_seed(hass, entry.entry_id))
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
