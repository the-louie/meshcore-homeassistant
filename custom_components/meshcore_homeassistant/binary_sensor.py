"""Whether each owned node's clock is set."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LouConfigEntry
from .const import SIGNAL_NEW_NODE
from .entity import LouEntity

CLOCK_SET = BinarySensorEntityDescription(
    key="clock_set",
    translation_key="clock_set",
    entity_category=EntityCategory.DIAGNOSTIC,
)


async def async_setup_entry(
    hass: HomeAssistant, entry: LouConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    added: set[str] = set()

    @callback
    def _new_node(key: str) -> None:
        if key not in added:
            added.add(key)
            async_add_entities([LouClockSet(hub, key, CLOCK_SET)])

    for key in list(hub.nodes):
        _new_node(key)
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_NEW_NODE.format(entry_id=entry.entry_id), _new_node)
    )


class LouClockSet(LouEntity, BinarySensorEntity):
    @property
    def is_on(self) -> bool | None:
        node = self.node
        return None if node is None else node.clock_set
