"""Sensors of each owned node: battery, uptime, firmware, last heard, and for a node without
Wi-Fi the Observer that caught its announce, the SNR and the hops. A node with Wi-Fi also has
its counters and neighbours (filled by its Refresh button) and its last command."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LouConfigEntry
from . import battery
from .const import CONF_CHEMISTRY, DOMAIN, SIGNAL_NEW_NODE, SOURCE_ALIVE, SOURCE_ANNOUNCE
from .entity import LouEntity
from .hub import LouHub, NodeState
from .lou import keys


@dataclass(frozen=True, kw_only=True)
class LouSensorDescription(SensorEntityDescription):
    value_fn: Callable[[NodeState, str], Any]
    applies: Callable[[NodeState, str], bool] = lambda node, chemistry: True


def _volts(node: NodeState, _chemistry: str) -> float | None:
    return None if node.battery_mv is None else node.battery_mv / 1000


def _percent(node: NodeState, chemistry: str) -> int | None:
    return battery.percent(node.battery_mv, chemistry)


def _announce_only(node: NodeState, _chemistry: str) -> bool:
    return node.source == SOURCE_ANNOUNCE


def _catcher(attr: str) -> Callable[[NodeState, str], Any]:
    return lambda node, _chemistry: None if node.catcher is None else getattr(node.catcher, attr)


SENSORS: tuple[LouSensorDescription, ...] = (
    LouSensorDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=_volts,
    ),
    LouSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_percent,
        applies=lambda node, chemistry: chemistry != battery.NONE,
    ),
    LouSensorDescription(
        key="uptime",
        translation_key="uptime",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.DAYS,
        suggested_display_precision=1,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda node, _c: node.uptime,
    ),
    LouSensorDescription(
        key="firmware",
        translation_key="firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda node, _c: node.version or None,
    ),
    LouSensorDescription(
        key="last_heard",
        translation_key="last_heard",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda node, _c: node.last_heard,
    ),
    LouSensorDescription(
        key="command_key",
        translation_key="command_key",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda node, _c: node.owner[: keys.NODE_HEX_LEN] or None,
    ),
    LouSensorDescription(
        key="observer",
        translation_key="observer",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_catcher("name"),
        applies=_announce_only,
    ),
    LouSensorDescription(
        key="snr",
        translation_key="snr",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_catcher("snr"),
        applies=_announce_only,
    ),
    LouSensorDescription(
        key="hops",
        translation_key="hops",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_catcher("hops"),
        applies=_announce_only,
    ),
)


@dataclass(frozen=True, kw_only=True)
class LouStatDescription(SensorEntityDescription):
    """One value of the node's `get stats` or `neighbors` answer, as the last Refresh read it."""

    stat: str


def _stat(key: str, stat: str, **kw: Any) -> LouStatDescription:
    return LouStatDescription(
        key=key, translation_key=key, stat=stat, entity_category=EntityCategory.DIAGNOSTIC, **kw
    )


STATS: tuple[LouStatDescription, ...] = (
    _stat("neighbours", "neighbours", state_class=SensorStateClass.MEASUREMENT),
    _stat(
        "noise_floor",
        "noise_floor",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    _stat("packets_sent", "packets_sent", state_class=SensorStateClass.TOTAL_INCREASING),
    _stat("packets_received", "packets_received", state_class=SensorStateClass.TOTAL_INCREASING),
    _stat("receive_errors", "recv_errors", state_class=SensorStateClass.TOTAL_INCREASING),
    _stat(
        "airtime_tx",
        "tx_air_secs",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    _stat(
        "airtime_rx",
        "rx_air_secs",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
)

LAST_COMMAND = SensorEntityDescription(key="last_command", translation_key="last_command")


def chemistry_of(entry: LouConfigEntry, key: str) -> str:
    return (entry.options.get(CONF_CHEMISTRY) or {}).get(key, battery.DEFAULT)


async def async_setup_entry(
    hass: HomeAssistant, entry: LouConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    added: set[str] = set()
    registry = er.async_get(hass)

    @callback
    def _new_node(key: str) -> None:
        node = hub.nodes[key]
        chemistry = chemistry_of(entry, key)
        entities = []
        for description in SENSORS:
            unique_id = f"{key}_{description.key}"
            if unique_id in added:
                continue
            if not description.applies(node, chemistry):
                old = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
                if old is not None:
                    registry.async_remove(old)  # e.g. the percentage after "none" was chosen
                continue
            added.add(unique_id)
            entities.append(LouSensor(hub, key, description, chemistry))
        if f"{key}_{LAST_COMMAND.key}" not in added:
            added.add(f"{key}_{LAST_COMMAND.key}")
            entities.append(LouLastCommandSensor(hub, key, LAST_COMMAND))
        if node.source == SOURCE_ALIVE and f"{key}_stats" not in added:
            added.add(f"{key}_stats")
            entities.extend(LouStatSensor(hub, key, description) for description in STATS)
        if entities:
            async_add_entities(entities)

    for key in list(hub.nodes):
        _new_node(key)
    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_NEW_NODE.format(entry_id=entry.entry_id), _new_node)
    )


class LouSensor(LouEntity, SensorEntity):
    entity_description: LouSensorDescription

    def __init__(self, hub: LouHub, key: str, description: LouSensorDescription, chemistry: str) -> None:
        super().__init__(hub, key, description)
        self._chemistry = chemistry

    @property
    def native_value(self) -> float | int | str | datetime | None:
        node = self.node
        return None if node is None else self.entity_description.value_fn(node, self._chemistry)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        node = self.node
        if self.entity_description.key == "observer" and node is not None and node.catcher is not None:
            return {"observer_key": node.catcher.key}
        if self.entity_description.key == "command_key" and node is not None and node.owner:
            return {"command_key": node.owner, "in_use": node.owner == self.hub.opener.public_key}
        return None


class LouStatSensor(LouEntity, SensorEntity):
    entity_description: LouStatDescription

    @property
    def native_value(self) -> int | None:
        return self.hub.stats.get(self.key, {}).get(self.entity_description.stat)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        stats = self.hub.stats.get(self.key)
        if not stats or self.entity_description.stat not in stats:
            return None
        if self.entity_description.stat == "neighbours":
            return {"neighbours": stats.get("neighbour_list", [])}
        return None


class LouLastCommandSensor(LouEntity, SensorEntity):
    """The last command sent to the node and what became of it; its history is the log."""

    @property
    def native_value(self) -> str | None:
        result = self.hub.last_command.get(self.key)
        return None if result is None else result.summary

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        result = self.hub.last_command.get(self.key)
        return None if result is None else result.as_dict()
