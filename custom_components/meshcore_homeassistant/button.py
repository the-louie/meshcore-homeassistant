"""Buttons of each node with Wi-Fi: reboot, send an advert, read the battery now, and refresh
the node's counters, neighbours and relay mode. A node without Wi-Fi gets none in this version."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LouConfigEntry
from .const import SIGNAL_NEW_NODE, SOURCE_ALIVE
from .control import Commander, CommandResult
from .entity import LouEntity


@dataclass(frozen=True, kw_only=True)
class LouButtonDescription(ButtonEntityDescription):
    press_fn: Callable[[Commander, str], Awaitable[CommandResult]]


BUTTONS: tuple[LouButtonDescription, ...] = (
    LouButtonDescription(
        key="reboot",
        device_class=ButtonDeviceClass.RESTART,
        entity_category=EntityCategory.CONFIG,
        press_fn=lambda commander, key: commander.reboot(key),
    ),
    LouButtonDescription(
        key="advert",
        translation_key="advert",
        press_fn=lambda commander, key: commander.advert(key),
    ),
    LouButtonDescription(
        key="read_battery",
        translation_key="read_battery",
        press_fn=lambda commander, key: commander.read_battery(key),
    ),
    LouButtonDescription(
        key="refresh",
        translation_key="refresh",
        entity_category=EntityCategory.DIAGNOSTIC,
        press_fn=lambda commander, key: commander.refresh(key),
    ),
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
        async_add_entities([LouButton(hub, key, description) for description in BUTTONS])

    for key in list(hub.nodes):
        _new_node(key)
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_NEW_NODE.format(entry_id=entry.entry_id), _new_node)
    )


class LouButton(LouEntity, ButtonEntity):
    entity_description: LouButtonDescription

    async def async_press(self) -> None:
        await self.entity_description.press_fn(self.hub.commander, self.key)
