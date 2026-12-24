"""The relay of each node with Wi-Fi, as a select: off, own or any (`set relay off|own|any`).

The node's alive message says whether it relays (own or any) or not (off). Which of own and
any it is comes from the last answer that said so: a `set relay` from here, or the `get relay`
that Refresh sends. Until then a relaying lou-20 node is own (it knows no any) and a later one
is unknown. The mode shown last is kept over a reload and a restart of Home Assistant."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import LouConfigEntry
from .const import SIGNAL_NEW_NODE, SOURCE_ALIVE
from .entity import LouEntity
from .lou import commands

RELAY = SelectEntityDescription(
    key="relay",
    translation_key="relay",
    entity_category=EntityCategory.CONFIG,
    options=list(commands.RELAY_MODES),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: LouConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    added: set[str] = set()

    @callback
    def _new_node(key: str) -> None:
        if key in added or hub.nodes[key].source != SOURCE_ALIVE:
            return
        added.add(key)
        async_add_entities([LouRelaySelect(hub, key, RELAY)])

    for key in list(hub.nodes):
        _new_node(key)
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_NEW_NODE.format(entry_id=entry.entry_id), _new_node)
    )


class LouRelaySelect(LouEntity, SelectEntity, RestoreEntity):
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in commands.RELAY_MODES and last.state != "off":
            self.hub.relay_mode.setdefault(self.key, last.state)

    @property
    def current_option(self) -> str | None:
        node = self.node
        if node is None or node.extra.get("relay") is None:
            return None
        if not node.extra["relay"]:
            return "off"
        known = self.hub.relay_mode.get(self.key)
        if known is not None:
            return known
        return "own" if node.version.startswith("lou-20") else None

    async def async_select_option(self, option: str) -> None:
        await self.hub.commander.set_relay(self.key, option)
