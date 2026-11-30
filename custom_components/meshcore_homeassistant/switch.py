"""The relay switch of each node with Wi-Fi: `set relay own` or `set relay off`. Its state is
what the node's alive message says (relaying or not), and after an answered command what was
set, until the next alive message."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LouConfigEntry
from .const import SIGNAL_NEW_NODE, SOURCE_ALIVE
from .entity import LouEntity

RELAY = SwitchEntityDescription(key="relay", translation_key="relay", entity_category=EntityCategory.CONFIG)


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
        async_add_entities([LouRelaySwitch(hub, key, RELAY)])

    for key in list(hub.nodes):
        _new_node(key)
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_NEW_NODE.format(entry_id=entry.entry_id), _new_node)
    )


class LouRelaySwitch(LouEntity, SwitchEntity):
    @property
    def is_on(self) -> bool | None:
        node = self.node
        return None if node is None else node.extra.get("relay")

    async def async_turn_on(self, **_kwargs: Any) -> None:
        await self.hub.commander.set_relay(self.key, True)

    async def async_turn_off(self, **_kwargs: Any) -> None:
        await self.hub.commander.set_relay(self.key, False)
