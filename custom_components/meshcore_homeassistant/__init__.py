"""meshcore-homeassistant: the battery and state of a MeshCore lou node owner's nodes, and
remote control of those with Wi-Fi.

Reads the sealed alive messages and the shared node store on the lou command broker, opens
those sealed to the owner's command key, and makes a device of each node. A node with Wi-Fi
can be commanded over the broker (buttons, a relay switch, the `send_command` action): each
command is checked against the deny list, signed and sealed with the owner's key, and sent to
that node alone. Nothing here transmits on the mesh by itself.

The owner's node book (W-42) is read and written as a full peer of mccontrol: the merged book
is kept in a Store, a device removed here is a removal there, and a node in the book but not
heard yet is a device too.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.components import persistent_notification
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .const import CONF_ASKED, CONF_BOOK, CONF_OLD_KEYS, CONF_SEED, DOMAIN
from .beacon_map import REFRESH, beacon_cache, regions_for
from .control import Commander, counter_store
from .hub import LouHub, login_seed
from .map_card import async_register_card, async_register_websocket
from .rekey import has_backups, offer_store, restore_offer, sweep_backups
from .services import async_setup_services

BOOK_CHECK = timedelta(hours=1)  # a book over 30 days old is written again
BOOK_NOTICE = (
    "Your node list is kept sealed on the command server so your other mccontrol and Home Assistant see it; "
    "only your key opens it. Switch it off in this integration's options."
)

BACKUP_LEFT = (
    "This entry is deleted, but a key backup file made by `replace_key` is still in `/config/www` "
    "(`meshcore-key-….json`). It can be the only copy of your nodes' key: import it into mccontrol first if you "
    "have not. Then delete the file; Home Assistant does it by itself only if it is not restarted within 24 hours "
    "of the replacement."
)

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
    await restore_offer(hass, entry)
    hub = LouHub(
        hass,
        entry.entry_id,
        entry.data[CONF_SEED],
        login_seed(hass, entry.entry_id),
        old_keys=entry.data.get(CONF_OLD_KEYS),
        asked=entry.data.get(CONF_ASKED),
        book_on=entry.options.get(CONF_BOOK, True),
    )
    hub.commander = Commander(hass, hub, entry.entry_id)
    hub.options = dict(entry.options)

    @callback
    def _old_keys_changed() -> None:
        """A replaced key gained or lost a node, or was dropped: keep the entry in step."""
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_OLD_KEYS: hub.old_keys()})

    hub.on_old_keys_changed = _old_keys_changed
    store = book_store(hass, entry.entry_id)
    stored = await store.async_load() or {}
    hub.book_load(stored)
    notice = bool(stored.get("notice")) or hub.book_on
    hub.on_book_changed = lambda: store.async_delay_save(lambda: {**hub.book_state(), "notice": notice}, 2)
    if hub.book_on and not stored.get("notice"):  # said plainly at first use
        persistent_notification.async_create(hass, BOOK_NOTICE, title="MeshCore: your node list",
                                             notification_id=f"{DOMAIN}_{entry.entry_id}_book")
        await store.async_save({**hub.book_state(), "notice": True})
    entry.runtime_data = hub
    await hass.async_add_executor_job(sweep_backups, hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await hub.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    async def _refresh_map(_now=None) -> None:
        """Beacon's positions for the map card, every 15 minutes (once per region, shared)."""
        await beacon_cache(hass).refresh(regions_for([hub]))

    entry.async_on_unload(async_track_time_interval(hass, _refresh_map, REFRESH, name=f"{DOMAIN} map"))

    @callback
    def _hourly(_now) -> None:
        hub.book_schedule()
        hass.async_add_executor_job(sweep_backups, hass)

    entry.async_on_unload(async_track_time_interval(hass, _hourly, BOOK_CHECK, name=f"{DOMAIN} hourly"))
    return True


def book_store(hass: HomeAssistant, entry_id: str) -> Store:
    """The merged node book of one entry: no key, no secret. One Store per entry for the life of
    Home Assistant, so a reload reads a save still waiting."""
    stores = hass.data.setdefault(DOMAIN, {}).setdefault("book_stores", {})
    if entry_id not in stores:
        stores[entry_id] = Store(hass, 1, f"{DOMAIN}.{entry_id}.book")
    return stores[entry_id]


async def async_remove_entry(hass: HomeAssistant, entry: LouConfigEntry) -> None:
    """The entry deleted: its kept book and counters go too (the server's copy of the book stays
    until it expires). A key backup file is never deleted here: it can be the only copy of the key."""
    await book_store(hass, entry.entry_id).async_remove()
    hass.data.get(DOMAIN, {}).get("book_stores", {}).pop(entry.entry_id, None)
    await counter_store(hass, entry.entry_id).async_remove()
    await offer_store(hass, entry.entry_id).async_remove()
    if await hass.async_add_executor_job(has_backups, hass):
        persistent_notification.async_create(hass, BACKUP_LEFT, title="MeshCore: a key backup file is left",
                                             notification_id=f"{DOMAIN}_backup_left")


async def async_remove_config_entry_device(hass: HomeAssistant, entry: LouConfigEntry, device: dr.DeviceEntry) -> bool:
    """A node's device removed by the owner: a removal in the book, so the node stays out here and
    in every mccontrol until the owner adds it back, heard again or not."""
    key = next((i[1] for i in device.identifiers if i[0] == DOMAIN), None)
    if key is not None and getattr(entry, "runtime_data", None) is not None:
        entry.runtime_data.book_remove(key)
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
