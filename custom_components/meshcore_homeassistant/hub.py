"""The connection to the command broker and the owner's nodes found there.

The client subscribes to `mcc/alive/+` and `mcc/node/+` to read the nodes, and to `mcc/r/<RID>`
for the answers to commands. It publishes only what `control.Commander` hands it: a sealed
command to one node, on `mcc/cmd/<KEY>`, after a person or an automation asked for it. It sets
no will. The broker login is a token made with a throwaway key drawn at random (never the
owner's command key), kept for the life of Home Assistant so a reload does not count as a new
login key on the broker; the RID is drawn at random for each hub.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    BROKER_HOST,
    BROKER_PORT,
    DOMAIN,
    SIGNAL_NEW_NODE,
    SIGNAL_NODE_UPDATED,
    SOURCE_ALIVE,
    SOURCE_ANNOUNCE,
)
from .lou import keys, mcc3, token

if TYPE_CHECKING:
    from .control import CommandResult, Commander

_LOGGER = logging.getLogger(__name__)

SUBSCRIPTIONS = (mcc3.ALIVE_FILTER, mcc3.NODE_FILTER)


@dataclass(frozen=True)
class Catcher:
    """The Observer that caught a node's newest announce, the best of its catchers."""

    key: str
    name: str
    snr: float  # dB
    hops: int


@dataclass(frozen=True)
class NodeState:
    """What the newest message from one owned node says."""

    key: str
    source: str
    name: str
    version: str
    boot: int
    sequence: int
    uptime: int
    clock: int
    battery_mv: int | None
    last_heard: datetime | None
    catcher: Catcher | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    owner: str = ""  # the public command key its message opened under

    @property
    def clock_set(self) -> bool:
        return self.clock != 0

    @property
    def short(self) -> str:
        return self.key[: keys.NODE_HEX_LEN]


def _ts(secs: int) -> datetime:
    return datetime.fromtimestamp(secs, UTC)


def _catcher_hops(c: dict) -> int:
    """A zero-hop state packet travelled no hops, whatever the field says."""
    return 0 if c["via"] == mcc3.VIA_ZERO_HOP else c["hops"]


def best_catcher(catchers: list[dict], own: dict[str, str]) -> dict | None:
    """mccontrol's order: the newest announce's catchers if any, then the owner's own
    Observer first, then the fewest hops, then the best SNR."""
    rows = [c for c in catchers if c["list"] == 0] or list(catchers)
    if not rows:
        return None
    return min(rows, key=lambda c: (c["key"] not in own, _catcher_hops(c), -c["snr"], -c["arrival"]))


class LouHub:
    """One config entry's view of the broker: every node whose sealed message opens with the
    owner's command key."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        seed_hex: str,
        login_seed: str,
        client_factory: Callable[[], Any] | None = None,
        old_keys: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.opener = mcc3.Opener(seed_hex)
        # Every key a node of this owner may be on: the key in use first, then keys replaced by
        # replace_key and kept for the nodes that did not move ({public: [node keys]}), then a
        # key being offered while replace_key runs. Read in the MQTT thread: replaced whole.
        self.openers: dict[str, mcc3.Opener] = {self.opener.public_key: self.opener}
        self.old_nodes: dict[str, set[str]] = {}
        self.kept_until: dict[str, float] = {}  # a replaced key stays at least this long (unix secs)
        for public, kept in (old_keys or {}).items():
            opener = mcc3.Opener(kept["seed"])
            if opener.public_key != public or public == self.opener.public_key:
                continue
            self.openers = {**self.openers, public: opener}
            self.old_nodes[public] = set(kept.get("nodes") or ())
            self.kept_until[public] = float(kept.get("kept_until") or 0)
        self._drop_unused_keys()
        self.on_old_keys_changed: Callable[[], None] | None = None
        self._waiters: dict[tuple[str, str], asyncio.Event] = {}
        self.relay_mode: dict[str, str] = {}  # per node: own or any, when a command told it
        self.rekeying = False
        self.nodes: dict[str, NodeState] = {}
        self._login_seed = login_seed
        self._client_factory = client_factory or _paho_client
        self._client = None
        self._seen_entries: dict[str, bytes] = {}  # paho thread only: store payloads already tried
        self.rid = mcc3.new_rid()
        self.reply_topic = mcc3.reply_topic(self.rid)
        self.connected = False
        self.commander: Commander | None = None
        self.stats: dict[str, dict[str, Any]] = {}  # per node: what the last Refresh read
        self.last_command: dict[str, CommandResult] = {}

    # -- reading a message (pure, runs in the MQTT thread) -------------------------------------

    def read(self, topic: str, payload: bytes, retained: bool, now: datetime | None = None) -> NodeState | None:
        """The node state one message gives, or None: another owner's, the will, a malformed or
        forged one, or a store entry already tried."""
        now = now or datetime.now(UTC)
        key = mcc3.alive_topic_key(topic)
        if key is not None:
            for owner, opener in self.openers.items():
                state, fields = opener.alive(key, payload)
                if state != "foreign":
                    break
            if state != "ours":
                return None  # the will (offline: the last reading stays) or someone else's
            clock = fields["clock"]
            heard = _ts(clock) if clock else (None if retained else now)
            return NodeState(
                key=key,
                source=SOURCE_ALIVE,
                name=fields["name"],
                version=fields["version"],
                boot=fields["boot"],
                sequence=fields["sequence"],
                uptime=fields["uptime"],
                clock=clock,
                battery_mv=fields["battery_mv"],  # lou-21; None from older nodes
                last_heard=heard,
                extra={"region": fields["region"], "relay": fields["relay"], "last_counter": fields["last_counter"]},
                owner=owner,
            )
        key = mcc3.node_entry_key(topic)
        if key is None or not payload:
            return None
        if self._seen_entries.get(key) == bytes(payload):
            return None
        fields = owner = None
        for owner, opener in self.openers.items():
            fields = opener.node(key, payload)
            if fields is not None:
                break
        self._seen_entries[key] = bytes(payload)
        if fields is None:
            return None
        current = [c for c in fields["catchers"] if c["list"] == 0] or fields["catchers"]
        heard = _ts(max(c["arrival"] for c in current)) if current else None
        own = {k: n.name for k, n in dict(self.nodes).items()}  # a copy: the loop may add one
        best = best_catcher(fields["catchers"], own)
        catcher = (
            Catcher(
                key=best["key"],
                name=own.get(best["key"]) or best["key"][: keys.NODE_HEX_LEN],
                snr=best["snr"] / 4,
                hops=_catcher_hops(best),
            )
            if best
            else None
        )
        return NodeState(
            key=key,
            source=SOURCE_ANNOUNCE,
            name=fields["name"],
            version=fields["version"],
            boot=fields["boot"],
            sequence=fields["sequence"],
            uptime=fields["uptime"],
            clock=fields["clock"],
            battery_mv=fields["battery_mv"] or None,  # 0: the board cannot read it
            last_heard=heard,
            catcher=catcher,
            owner=owner,
        )

    # -- applying it (event loop) --------------------------------------------------------------

    @callback
    def apply(self, node: NodeState) -> None:
        """Keep the newer of `node` and what is known; tell the entities."""
        old = self.nodes.get(node.key)
        if old is not None:
            if old.source == SOURCE_ALIVE and node.source == SOURCE_ANNOUNCE:
                return  # a node with an alive message of its own needs no announce
            if old.source == node.source:
                if (node.boot, node.sequence) < (old.boot, old.sequence):
                    return  # a stale copy
                if node.last_heard is None:
                    node = replace(node, last_heard=old.last_heard)
                if node.source == SOURCE_ALIVE and node.battery_mv is None and old.battery_mv is not None:
                    node = replace(node, battery_mv=old.battery_mv)  # read with a command; kept
        self.nodes[node.key] = node
        self._track_owner(node)
        waiter = self._waiters.get((node.key, node.owner))
        if waiter is not None:
            waiter.set()
        if old is not None and (old.version, old.name) != (node.version, node.name):
            registry = dr.async_get(self.hass)
            device = registry.async_get_device(identifiers={(DOMAIN, node.key)})
            if device is not None:
                registry.async_update_device(
                    device.id, sw_version=node.version or None, name=node.name or node.short
                )
        if old is None or old.source != node.source:
            async_dispatcher_send(self.hass, SIGNAL_NEW_NODE.format(entry_id=self.entry_id), node.key)
        async_dispatcher_send(self.hass, SIGNAL_NODE_UPDATED.format(entry_id=self.entry_id, key=node.key))

    # -- keys ------------------------------------------------------------------------------------

    def signer(self, key: str) -> mcc3.Opener:
        """The opener of the key the node is on: it signs and seals the node's commands."""
        node = self.nodes.get(key)
        return self.openers.get(node.owner, self.opener) if node is not None else self.opener

    def add_opener(self, opener: mcc3.Opener) -> None:
        self.openers = {**self.openers, opener.public_key: opener}

    def old_keys(self) -> dict[str, dict[str, Any]]:
        """The replaced keys still kept, for the config entry."""
        return {
            public: {"seed": self.openers[public].seed, "nodes": sorted(nodes),
                     "kept_until": int(self.kept_until.get(public, 0))}
            for public, nodes in self.old_nodes.items()
            if public in self.openers
        }

    def remove_opener(self, public: str) -> None:
        if public != self.opener.public_key and public not in self.old_nodes:
            self.openers = {k: v for k, v in self.openers.items() if k != public}

    def waiter(self, key: str, owner: str) -> asyncio.Event:
        """Set when a message from node `key` opens under `owner`'s key."""
        return self._waiters.setdefault((key, owner), asyncio.Event())

    def drop_waiter(self, key: str, owner: str) -> None:
        self._waiters.pop((key, owner), None)

    def _drop_unused_keys(self, now: float | None = None) -> bool:
        """Drop a replaced key no node is on, once the 30 days after its replacement are over:
        a node seen on it in that time is on its list and keeps it."""
        now = time.time() if now is None else now
        dropped = [p for p, nodes in self.old_nodes.items() if not nodes and now >= self.kept_until.get(p, 0)]
        for public in dropped:
            del self.old_nodes[public]
            self.kept_until.pop(public, None)
            self.openers = {k: v for k, v in self.openers.items() if k != public}
            _LOGGER.info("no node uses the replaced key %s any more; it is dropped", public[: keys.NODE_HEX_LEN])
        return bool(dropped)

    @callback
    def _track_owner(self, node: NodeState) -> None:
        """Keep each replaced key's list of nodes: a node seen on another key leaves it, a node
        seen on it joins it, and a key no node uses is dropped once its 30 days are over."""
        changed = False
        for public, nodes in list(self.old_nodes.items()):
            if node.owner == public and node.key not in nodes:
                nodes.add(node.key)
                changed = True
            elif node.owner != public and node.key in nodes and node.owner in (self.opener.public_key, *self.old_nodes):
                nodes.discard(node.key)
                changed = True
        changed = self._drop_unused_keys() or changed
        if changed and self.on_old_keys_changed is not None:
            self.on_old_keys_changed()

    @callback
    def update_node(self, key: str, battery_mv: int | None = None, **extra: Any) -> None:
        """What a command's answer told about the node: a battery reading, the relay's state.
        Kept until a newer message from the node says otherwise."""
        node = self.nodes.get(key)
        if node is None:
            return
        if battery_mv is not None:
            node = replace(node, battery_mv=battery_mv)
        if extra:
            node = replace(node, extra={**node.extra, **extra})
        self.apply(node)

    @callback
    def set_stats(self, key: str, values: dict[str, Any]) -> None:
        self.stats[key] = {**self.stats.get(key, {}), **values}
        async_dispatcher_send(self.hass, SIGNAL_NODE_UPDATED.format(entry_id=self.entry_id, key=key))

    @callback
    def set_last_command(self, result: CommandResult) -> None:
        self.last_command[result.node] = result
        async_dispatcher_send(self.hass, SIGNAL_NODE_UPDATED.format(entry_id=self.entry_id, key=result.node))

    # -- the connection --------------------------------------------------------------------------

    def _on_connect(self, client, _userdata, _flags, reason_code, _props=None) -> None:
        if getattr(reason_code, "is_failure", False):
            self.connected = False
            _LOGGER.warning("%s refused the login: %s", BROKER_HOST, reason_code)
            return
        _LOGGER.debug("connected to %s", BROKER_HOST)
        for topic in (*SUBSCRIPTIONS, self.reply_topic):
            client.subscribe(topic, qos=1)
        self.connected = True

    def _on_disconnect(self, _client, _userdata, *_args) -> None:
        self.connected = False

    def publish(self, topic: str, payload: str) -> bool:
        """Publish one sealed command (executor thread). False when the broker did not take it."""
        client = self._client
        if client is None or not self.connected:
            return False
        info = client.publish(topic, payload, qos=1)
        if info.rc != 0:
            return False
        try:
            info.wait_for_publish(timeout=10)
        except (RuntimeError, ValueError):
            return False
        return bool(info.is_published())

    def _on_pre_connect(self, client, _userdata) -> None:
        """A fresh token before every connect and reconnect: a token lives a day."""
        client.username_pw_set(token.username(self._login_seed), token.make(self._login_seed, BROKER_HOST))

    def _on_message(self, _client, _userdata, msg) -> None:
        if msg.topic == self.reply_topic:
            if self.commander is not None and msg.payload:
                self.commander.on_result(bytes(msg.payload))
            return
        try:
            node = self.read(msg.topic, msg.payload, bool(msg.retain))
        except Exception:  # noqa: BLE001 -- one bad message must not stop the client
            _LOGGER.debug("could not read a message on %s", msg.topic, exc_info=True)
            return
        if node is not None:
            self.hass.loop.call_soon_threadsafe(self.apply, node)

    def _start(self) -> None:
        client = self._client_factory()
        client.on_connect = self._on_connect
        client.on_pre_connect = self._on_pre_connect
        client.on_message = self._on_message
        client.on_disconnect = self._on_disconnect
        client.reconnect_delay_set(min_delay=5, max_delay=600)
        self._on_pre_connect(client, None)
        client.connect_async(BROKER_HOST, BROKER_PORT, keepalive=60)
        client.loop_start()
        self._client = client

    def _stop(self) -> None:
        client, self._client = self._client, None
        self.connected = False
        if client is not None:
            client.disconnect()
            client.loop_stop()

    async def async_start(self) -> None:
        await self.hass.async_add_executor_job(self._start)

    async def async_stop(self) -> None:
        await self.hass.async_add_executor_job(self._stop)


def _paho_client():
    import paho.mqtt.client as mqtt

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
    client.tls_set()
    return client


def login_seed(hass: HomeAssistant, entry_id: str) -> str:
    """The throwaway login key of this entry, drawn once per run of Home Assistant."""
    seeds = hass.data.setdefault(DOMAIN, {}).setdefault("login", {})
    if entry_id not in seeds:
        seeds[entry_id] = token.new_login_seed()
    return seeds[entry_id]
