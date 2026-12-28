"""The connection to the command broker and the owner's nodes found there.

The client subscribes to `mcc/alive/+` and `mcc/node/+` to read the nodes, and to `mcc/r/<RID>`
for the answers to commands. It publishes only what `control.Commander` hands it: a sealed
command to one node, on `mcc/cmd/<KEY>`, after a person or an automation asked for it; and,
unless switched off, the owner's node book (W-42) on its exact `mcc/book/<ID>`, which it reads
and stays subscribed to, retained, sealed, at most once a minute. It sets no will. The broker login is a token made with a throwaway key drawn at random (never the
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

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from .const import (
    BROKER_HOST,
    BROKER_PORT,
    DOMAIN,
    KEEP_SECS,
    OFFER_SECS,
    SIGNAL_BOOK_NODE,
    SIGNAL_NEW_NODE,
    SIGNAL_NODE_UPDATED,
    SOURCE_ALIVE,
    SOURCE_ANNOUNCE,
)
from .lou import book, keys, mcc3, token

if TYPE_CHECKING:
    from .control import CommandResult, Commander

_LOGGER = logging.getLogger(__name__)

SUBSCRIPTIONS = (mcc3.ALIVE_FILTER, mcc3.NODE_FILTER)


def _device_of(registry: dr.DeviceRegistry, key: str, entry_id: str) -> dr.DeviceEntry | None:
    """The node's device. `async_get_device` stops working in Home Assistant 2027.8; older
    versions do not have its successor."""
    if hasattr(registry, "async_get_device_by_identifier"):
        return registry.async_get_device_by_identifier((DOMAIN, key), entry_id)
    return registry.async_get_device(identifiers={(DOMAIN, key)})


def _of_entry(device: dr.DeviceEntry, entry_id: str) -> bool:
    """Whether the device is this entry's. `config_entries` stops working in Home Assistant
    2027.10; older versions do not have its successor."""
    if hasattr(device, "config_entry_id"):
        return device.config_entry_id == entry_id
    return entry_id in device.config_entries


BOOK_BY = "ha"
BOOK_WAIT_SECS = 2  # for the retained book after subscribing
BOOK_WRITE_GAP_SECS = 60
BOOK_OWN_NAME_AT = 1  # the time of a name the node gave itself: any name the owner gave is later and wins
BOOK_REAL_TIME = 1_000_000_000  # a name with an older time than this is one a node gave itself
BOOK_REWRITE_SECS = 30 * 86400  # the server clears a book not written for 180 days
BOOK_NOT_HEARD_MODEL = "lou node, not heard yet"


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


def _date_names(doc: dict[str, Any]) -> dict[str, Any]:
    """`doc` with a date on the owner's names that have none (time 0, given before there was a book):
    the oldest a real one can have, so that they win over a name a node gave itself, in every tool,
    and still yield to every name given since."""
    nodes = dict(doc["nodes"])
    for key, entry in nodes.items():
        fields = entry.get("f") or {}
        name = fields.get("name")
        if book._stamped(name) and name[1] == 0 and isinstance(name[0], str) and name[0]:
            nodes[key] = {**entry, "f": {**fields, "name": [name[0], BOOK_REAL_TIME]}}
    return {**doc, "nodes": nodes}


def _after(kept: Any, now: int) -> int:
    """The time for a book field's new value: later than the one it replaces, also when that was
    stamped by a clock that was ahead. The larger time wins a merge, so the change would be undone."""
    return max(now, int(kept[1]) + 1) if book._stamped(kept) else now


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
        asked: dict[str, float] | None = None,
        book_on: bool = True,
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
        self.asked: dict[str, float] = dict(asked or {})  # may_have_a_new_key: when a node was asked with a new key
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
        self.stopped = False  # after async_stop nothing more is heard here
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
        # The owner's node book: the merged document, kept in a Store by __init__.py.
        self.book_on = book_on
        self.book_id, _ = book.book_ids(seed_hex)
        self.book_topic = book.topic(self.book_id)
        self.book_doc: dict[str, Any] = book.empty(BOOK_BY)
        self.book_counter = 0  # the highest counter read or written
        self.book_last_write = 0.0
        self.book_server: dict[str, Any] | None = None  # the copy last read from (or written to) the server
        self.book_ready = False  # the retained book came, or BOOK_WAIT_SECS passed after subscribing
        self.book_written_id: str | None = None  # the ID the doc was last written under
        self.on_book_changed: Callable[[], None] | None = None
        self._book_timer: Callable[[], None] | None = None
        self._book_wait: Callable[[], None] | None = None
        self._hidden: dict[str, NodeState] = {}  # removed in the book, heard since this hub started
        self._removed_live: set[str] = set()  # their entities went this run: a re-add reloads the entry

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
            extra={"last_counter": fields["last_counter"]},
            owner=owner,
        )

    # -- applying it (event loop) --------------------------------------------------------------

    @callback
    def apply(self, node: NodeState) -> None:
        """Keep the newer of `node` and what is known; tell the entities. A node removed in the
        book stays hidden; what its message says is still evidence for the book."""
        if not self._book_listed(node.key):
            old = self._hidden.get(node.key)
            if old is not None and old.source == SOURCE_ALIVE and node.source == SOURCE_ANNOUNCE:
                return  # a node with an alive message of its own needs no announce
            if old is not None and old.source == node.source and (node.boot, node.sequence) < (old.boot, old.sequence):
                return  # a stale copy: its name must not count as a new one
            self._book_evidence(node, old)
            self._hidden[node.key] = node
            self._track_owner(node)  # the owner may add it back: its key must still be here
            return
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
        if node.extra.get("relay") is False:
            self.relay_mode.pop(node.key, None)  # switched on again it may be either
        self._track_owner(node)
        waiter = self._waiters.get((node.key, node.owner))
        if waiter is not None:
            waiter.set()
        if old is not None and (old.version, old.name) != (node.version, node.name):
            registry = dr.async_get(self.hass)
            device = _device_of(registry, node.key, self.entry_id)
            if device is not None:
                registry.async_update_device(
                    device.id, sw_version=node.version or None, name=node.name or node.short
                )
        if old is None or old.source != node.source:
            async_dispatcher_send(self.hass, SIGNAL_NEW_NODE.format(entry_id=self.entry_id), node.key)
        async_dispatcher_send(self.hass, SIGNAL_NODE_UPDATED.format(entry_id=self.entry_id, key=node.key))
        self._book_evidence(node, old)

    # -- the owner's node book (W-42) -----------------------------------------------------------

    def _book_listed(self, key: str) -> bool:
        entry = self.book_doc["nodes"].get(key)
        return entry is None or book.listed(entry)

    @callback
    def _book_evidence(self, node: NodeState, old: NodeState | None) -> None:
        """`name`, `ver` and `meshOnly` from an alive message or announce, when they change. The
        name is the node's own. While the book has no name from the owner it is kept up to date, with
        the oldest times there are, since the owner's may be in a server's copy that has not come
        yet. A name from the owner is never written over, the same rule as in mccontrol. One with a
        real date that is the node's own former name, letter for letter, was not made up by the owner:
        it follows when the node is renamed. An announce can be older than the alive message after it,
        so two names from different sources are no rename. Never sets `added`."""
        entry = self.book_doc["nodes"].get(node.key) or {"added": None, "removed": None, "f": {}}
        fields = entry.get("f") if isinstance(entry.get("f"), dict) else {}
        now = int(time.time())
        learned: dict[str, Any] = {}
        kept = fields.get("name")
        own = not book._stamped(kept) or kept[1] < BOOK_REAL_TIME
        renamed = old is not None and old.source == node.source and old.name not in ("", node.name)
        if node.name and (own or (renamed and kept[0] == old.name)):
            learned["name"] = node.name
        if node.version:
            learned["ver"] = node.version
        learned["meshOnly"] = node.source == SOURCE_ANNOUNCE
        changed = {
            name: [value, _after(fields.get(name), BOOK_OWN_NAME_AT if name == "name" and own else now)]
            for name, value in learned.items()
            if not (book._stamped(fields.get(name)) and fields[name][0] == value)
        }
        if not changed:
            return
        doc = {**self.book_doc, "nodes": {**self.book_doc["nodes"], node.key: {**entry, "f": {**fields, **changed}}}}
        self.book_set(book.merge(self.book_doc, doc))

    @callback
    def book_set(self, doc: dict[str, Any], removing: str | None = None) -> None:
        """Take a merged book: hide what it removes, show what it lists, keep it, write it.
        `removing`: the device Home Assistant is removing itself."""
        self.book_doc = doc
        registry = dr.async_get(self.hass)
        for key, entry in doc["nodes"].items():
            device = _device_of(registry, key, self.entry_id)
            if not book.listed(entry):
                node = self.nodes.pop(key, None)
                if node is not None:
                    self._hidden[key] = node
                if device is not None and _of_entry(device, self.entry_id) and key != removing:
                    registry.async_remove_device(device.id)
                    self._removed_live.add(key)
                continue
            if key in self._removed_live:
                self._removed_live.discard(key)
                self._hidden.pop(key, None)
                self.hass.config_entries.async_schedule_reload(self.entry_id)  # its entities went this run
                continue
            if key in self._hidden:
                self.apply(self._hidden.pop(key))
            elif key not in self.nodes:
                self._book_device(registry, device, key, entry)
        if self.on_book_changed is not None:
            self.on_book_changed()
        self.book_schedule()

    @callback
    def _book_device(self, registry: dr.DeviceRegistry, device: dr.DeviceEntry | None, key: str, entry: dict) -> None:
        """A device for a node in the book but not heard since the start: its name and version from
        the book, its entity unavailable until a message from it opens. A node heard before a restart
        keeps the name it reported: the owner's name in the book is only for one never heard. It keeps
        its version too when the book has none."""
        fields = entry.get("f") if isinstance(entry.get("f"), dict) else {}
        name = fields.get("name", [None])[0] if book._stamped(fields.get("name")) else None
        ver = fields.get("ver", [None])[0] if book._stamped(fields.get("ver")) else None
        name = name if isinstance(name, str) and name else key[: keys.NODE_HEX_LEN]
        model = BOOK_NOT_HEARD_MODEL
        if device is not None and device.name and device.model != BOOK_NOT_HEARD_MODEL:
            name, model = device.name, device.model
        ver = ver if isinstance(ver, str) and ver else device.sw_version if device is not None else None
        if device is None or device.name != name or device.sw_version != ver:
            registry.async_get_or_create(
                config_entry_id=self.entry_id,
                identifiers={(DOMAIN, key)},
                name=name,
                manufacturer="MeshCore",
                model=model,
                sw_version=ver,
                serial_number=key,
            )
        async_dispatcher_send(self.hass, SIGNAL_BOOK_NODE.format(entry_id=self.entry_id), key)

    def book_only(self) -> list[str]:
        """Nodes listed in the book and not heard yet."""
        return [k for k, e in self.book_doc["nodes"].items() if book.listed(e) and k not in self.nodes]

    @callback
    def book_remove(self, key: str) -> None:
        """The owner removed the node's device in Home Assistant: a removal in the book."""
        entry = self.book_doc["nodes"].get(key) or {"added": None, "removed": None, "f": {}}
        # the owner's latest act wins, also over an add from a peer whose clock is ahead
        removed = max(int(time.time()), (entry.get("added") or 0) + 1, entry.get("removed") or 0)
        doc = {**self.book_doc, "nodes": {**self.book_doc["nodes"], key: {**entry, "removed": removed}}}
        self._removed_live.add(key)
        self.book_set(book.merge(self.book_doc, doc), removing=key)

    @callback
    def book_add(self, key: str, name: str | None = None) -> None:
        """The owner's add: `added` now (after any removal), and the name as the owner's label."""
        now = int(time.time())
        entry = self.book_doc["nodes"].get(key) or {"added": None, "removed": None, "f": {}}
        removed = entry.get("removed")
        added = max(now, (removed + 1) if isinstance(removed, int) else 0, entry.get("added") or 0)
        fields = entry.get("f") if isinstance(entry.get("f"), dict) else {}
        if name:
            fields = {**fields, "name": [name, _after(fields.get("name"), now)]}
        doc = {**self.book_doc, "nodes": {**self.book_doc["nodes"], key: {**entry, "added": added, "f": fields}}}
        self.book_set(book.merge(self.book_doc, doc))

    @callback
    def book_received(self, counter: int | None, doc: dict[str, Any] | None) -> None:
        """A book read on the exact topic (None: the server's copy was cleared)."""
        self.book_ready = True
        self.book_server = doc
        if counter is not None:
            self.book_counter = max(self.book_counter, counter)
        if doc is None:
            self.book_schedule()
            return
        self.book_set(book.merge(self.book_doc, _date_names(doc)))

    def book_needs_write(self, now: float) -> bool:
        server = self.book_server
        if server is None:
            return bool(self.book_doc["nodes"])
        return book.differs(self.book_doc, server) or now - int(server.get("at") or 0) > BOOK_REWRITE_SECS

    @callback
    def book_schedule(self) -> None:
        """Write the book when it differs from the server's, at most once a minute."""
        if not self.book_on or self._book_timer is not None or self.hass is None:
            return
        delay = min(BOOK_WRITE_GAP_SECS, max(0.0, self.book_last_write + BOOK_WRITE_GAP_SECS - time.time()))

        @callback
        def _due(_now) -> None:
            self._book_timer = None
            self.hass.async_create_task(self.book_flush(), eager_start=True)

        self._book_timer = async_call_later(self.hass, delay, _due)

    async def book_flush(self, now: float | None = None) -> str:
        """One write when it is due: `off`, `not-ready`, `waiting`, `unchanged`, `written`,
        `too-big` (the owner is told) or `failed` (tried again in a minute)."""
        now = time.time() if now is None else now
        if not self.book_on:
            return "off"
        if not (self.connected and self.book_ready):
            return "not-ready"
        if 0 <= now - self.book_last_write < BOOK_WRITE_GAP_SECS:   # below 0: the clock was ahead then
            self.book_schedule()
            return "waiting"
        if not self.book_needs_write(now):
            return "unchanged"
        try:
            out = book.prune({**self.book_doc, "at": int(now), "by": BOOK_BY}, self.book_server)
        except book.TooBig:
            persistent_notification.async_create(
                self.hass,
                "Your node list is too big for the command server even without the removed nodes, so it was not "
                "written. Remove nodes you no longer use.",
                title="MeshCore: node list not written",
                notification_id=f"{DOMAIN}_{self.entry_id}_book_too_big",
            )
            return "too-big"
        counter = max(int(now), self.book_counter + 1)
        payload = book.seal_book(self.opener.seed, out, counter)
        self.book_last_write = now
        if not await self.hass.async_add_executor_job(self.publish, self.book_topic, payload, True):
            self.book_schedule()
            return "failed"
        self.book_counter = counter
        self.book_server = out
        self.book_written_id = self.book_id
        if self.on_book_changed is not None:
            self.on_book_changed()
        return "written"

    async def book_clear(self) -> bool:
        """Switch the book off: stop reading, and clear the server's copy with an empty retained
        message. False when the broker did not take it."""
        self.book_on = False
        self.book_ready = False
        if self._book_timer is not None:
            self._book_timer()
            self._book_timer = None
        client = self._client
        if client is not None:
            await self.hass.async_add_executor_job(client.unsubscribe, self.book_topic)
        if await self.hass.async_add_executor_job(self.publish, self.book_topic, "", True):
            return True
        self.book_on = True  # not cleared: it stays on, and is read again
        if client is not None and self.connected:
            await self.hass.async_add_executor_job(client.subscribe, self.book_topic, 1)
            self._book_subscribed()
        return False

    def book_state(self) -> dict[str, Any]:
        """What the Store keeps: no key, no secret."""
        return {"doc": self.book_doc, "counter": self.book_counter, "last_write": self.book_last_write,
                "id": self.book_written_id}

    def book_load(self, data: dict[str, Any] | None) -> None:
        if not data or not isinstance(data.get("doc"), dict) or not isinstance(data["doc"].get("nodes"), dict):
            return
        self.book_doc = _date_names(book.clean(data["doc"]))
        self.book_counter = int(data.get("counter") or 0)
        self.book_last_write = float(data.get("last_write") or 0)
        self.book_written_id = data.get("id")

    # -- keys ------------------------------------------------------------------------------------

    def signer(self, key: str) -> mcc3.Opener:
        """The opener of the key the node is on: it signs and seals the node's commands."""
        node = self.nodes.get(key)
        return self.openers.get(node.owner, self.opener) if node is not None else self.opener

    def may_have_a_new_key(self, key: str, now: float) -> bool:
        """Whether the node took the offer of a new key and was asked with it in the last hour, and has
        sent nothing since: it is probably on the new key. An offer not taken lapses in an hour."""
        asked, node = self.asked.get(key), self.nodes.get(key)
        if asked is None or node is None or not 0 <= now - asked < OFFER_SECS:
            return False
        return node.last_heard is None or node.last_heard.timestamp() <= asked

    def on_its_key(self, key: str) -> None:
        """The node has answered on the key we think it is on: [may_have_a_new_key] is over, also after a reload."""
        if self.asked.pop(key, None) is not None and self.on_old_keys_changed is not None:
            self.on_old_keys_changed()

    def offer_key(self, opener: mcc3.Opener, until: float) -> None:
        """A key that nodes are about to be offered: kept like a replaced one, so that a node that
        takes it is followed there whatever becomes of its answer."""
        self.openers = {**self.openers, opener.public_key: opener}
        self.old_nodes[opener.public_key] = set()
        self.kept_until[opener.public_key] = until

    def old_keys(self) -> dict[str, dict[str, Any]]:
        """The replaced keys still kept, for the config entry."""
        return {
            public: {"seed": self.openers[public].seed, "nodes": sorted(nodes),
                     "kept_until": int(self.kept_until.get(public, 0))}
            for public, nodes in self.old_nodes.items()
            if public in self.openers
        }

    def hidden_nodes(self) -> list[NodeState]:
        """Nodes removed from the owner's list and heard since the start."""
        return list(self._hidden.values())

    def withdraw_key(self, public: str) -> None:
        """An offered key that no node can have taken."""
        self.old_nodes.pop(public, None)
        self.kept_until.pop(public, None)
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
        seen on it joins it, and a key no node uses is dropped once its 30 days are over. An announce
        heard before the key was replaced says nothing about where the node is now. After a later one
        the key stays 30 days more, so that a node that is on it after all can say so."""
        changed = False
        for public, nodes in list(self.old_nodes.items()):
            if node.owner == public and node.key not in nodes:
                nodes.add(node.key)
                changed = True
            elif node.owner != public and node.key in nodes and node.owner in (self.opener.public_key, *self.old_nodes):
                if node.source == SOURCE_ANNOUNCE:
                    replaced = self.kept_until.get(public, 0) - KEEP_SECS
                    if node.last_heard is None or node.last_heard.timestamp() <= replaced:
                        continue
                    self.kept_until[public] = max(self.kept_until.get(public, 0), time.time() + KEEP_SECS)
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
        topics = (*SUBSCRIPTIONS, self.reply_topic) + ((self.book_topic,) if self.book_on else ())
        for topic in topics:
            client.subscribe(topic, qos=1)
        self.connected = True
        if self.book_on:
            self.hass.loop.call_soon_threadsafe(self._book_subscribed)

    @callback
    def _book_subscribed(self) -> None:
        """Take the retained book if one comes in BOOK_WAIT_SECS, then write when it is due."""
        self.book_ready = False

        @callback
        def _waited(_now) -> None:
            self._book_wait = None
            if not self.book_ready:
                self.book_ready = True
                self.book_server = None
            self.book_schedule()

        if self._book_wait is not None:
            self._book_wait()
        self._book_wait = async_call_later(self.hass, BOOK_WAIT_SECS, _waited)

    def _on_disconnect(self, _client, _userdata, *_args) -> None:
        self.connected = False

    def publish(self, topic: str, payload: str, retain: bool = False) -> bool:
        """Publish one message, or the book retained (executor thread). False when the broker did not
        confirm it."""
        client = self._client
        if client is None or not self.connected:
            return False
        info = client.publish(topic, payload, qos=1, retain=retain) if retain else client.publish(topic, payload, qos=1)
        if info.rc != 0:
            return False
        try:
            info.wait_for_publish(timeout=10)
        except (RuntimeError, ValueError):
            return False
        return bool(info.is_published())

    def hand_over(self, topic: str, payload: str) -> bool:
        """Give one sealed command to the client (executor thread). False only when it can not go out any
        more: the client keeps a message through a broken connection and sends it when it is back."""
        client = self._client
        if client is None or not self.connected:
            return False
        return client.publish(topic, payload, qos=1).rc != 15  # MQTT_ERR_QUEUE_SIZE: it did not take it

    def _on_pre_connect(self, client, _userdata) -> None:
        """A fresh token before every connect and reconnect: a token lives a day."""
        client.username_pw_set(token.username(self._login_seed), token.make(self._login_seed, BROKER_HOST))

    def _on_message(self, _client, _userdata, msg) -> None:
        if msg.topic == self.reply_topic:
            if self.commander is not None and msg.payload:
                self.commander.on_result(bytes(msg.payload))
            return
        if msg.topic == self.book_topic:
            self._read_book(bytes(msg.payload or b""))
            return
        try:
            node = self.read(msg.topic, msg.payload, bool(msg.retain))
        except Exception:  # noqa: BLE001 -- one bad message must not stop the client
            _LOGGER.debug("could not read a message on %s", msg.topic, exc_info=True)
            return
        if node is not None:
            self.hass.loop.call_soon_threadsafe(self.apply, node)

    def _read_book(self, payload: bytes) -> None:
        """MQTT thread: open the book (or drop it silently) and hand it to the loop."""
        if not self.book_on:
            return
        if not payload:
            self.hass.loop.call_soon_threadsafe(self.book_received, None, None)
            return
        try:
            counter, doc = book.open_book(self.opener.seed, self.book_id, payload)
        except (book.Refused, ValueError):
            _LOGGER.debug("a book on %s did not open", self.book_topic[:17])
            return
        self.hass.loop.call_soon_threadsafe(self.book_received, counter, doc)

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
        self.stopped = True
        for cancel in (self._book_timer, self._book_wait):
            if cancel is not None:
                cancel()
        self._book_timer = self._book_wait = None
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
