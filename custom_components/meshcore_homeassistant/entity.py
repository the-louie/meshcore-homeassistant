"""The base of every entity: one owned node, one device."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity, EntityDescription

from .const import DOMAIN, SIGNAL_NODE_UPDATED, SOURCE_ALIVE
from .hub import LouHub, NodeState


def device_info(node: NodeState) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, node.key)},
        name=node.name or node.short,
        manufacturer="MeshCore",
        model="lou node with Wi-Fi" if node.source == SOURCE_ALIVE else "lou node without Wi-Fi",
        sw_version=node.version or None,
        serial_number=node.key,
    )


class LouEntity(Entity):
    """An entity of one node, updated when a newer message from it opens."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: LouHub, key: str, description: EntityDescription) -> None:
        self.hub = hub
        self.key = key
        self.entity_description = description
        self._attr_unique_id = f"{key}_{description.key}"
        node = hub.nodes.get(key)
        # A node in the book but not heard yet: its device was made from the book (hub.py).
        self._attr_device_info = device_info(node) if node else DeviceInfo(identifiers={(DOMAIN, key)})

    @property
    def node(self) -> NodeState | None:
        return self.hub.nodes.get(self.key)

    @property
    def available(self) -> bool:
        return self.node is not None

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_NODE_UPDATED.format(entry_id=self.hub.entry_id, key=self.key),
                self._updated,
            )
        )

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()
