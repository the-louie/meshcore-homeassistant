"""Commanding one node: the deny list, the counter, the sealed command and its sealed result.

The way mccontrol-cli sends on the mcc3 plane (`mccontrol/plane.py` send, `mccontrol/store.py`
next_counter): the command is signed by the owner's command key and sealed under K_cmd, both
of which only the owner and the node hold; it goes to `mcc/cmd/<KEY>`, and the node's sealed
result comes back on `mcc/r/<RID>`, a reply topic drawn at random once per connection and
named only inside the command. A result that opens under K_cmd is the node's own word.

Before anything is sealed the command is checked against the spec's deny list, so a denied
command never leaves Home Assistant. There is no limit of the integration's own: the node keeps
50 commands an hour (operator 2026-11-30), and answers `rate-limited` over it.

The counter is `max(now, highest known + 1)`: the highest this integration sent to the node,
or the highest the node's alive message says it accepted. It is the same scheme as mccontrol's,
so mccontrol and Home Assistant can both command one node: each takes the time, and each
learns the other's from the alive. It is stored before the command is sent.

A node without Wi-Fi is reached through one of the owner's own nodes that relays (`lou/relay.py`):
the signed command goes sealed inside a forward to `mcc/cmd/<RELAY KEY>`, the relay sends it once
on the air, and the node's sealed answer comes back inside the relay's result. One press is one
request: nothing is sent again by itself, and never to several nodes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import logging
import threading
import time
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, SOURCE_ALIVE
from .lou import commands, denylist, mcc3, relay

if TYPE_CHECKING:
    from .hub import LouHub

_LOGGER = logging.getLogger(__name__)

WAIT_SECS = 20.0  # then: no answer (W-69)
RESTART_SECS = 100.0  # after WAIT_SECS, for a restarted node's new alive message (seen within 40 s of the press)
TTL_SECS = 300  # mccontrol's default expiry
RELAY_WAIT_SECS = 135.0  # the relay waits 120 s for the node's answer before it says there was none
RELAY_TTL_SECS = 150  # a relay refuses an expiry more than 300 s ahead of its own clock
PUBLISH_SECS = 10.0
CLOCK_SET_AFTER = 1_700_000_000  # Home Assistant's clock is taken as unset before 2023-11
STORE_VERSION = 1

ANSWERED = "answered"
REFUSED = "refused"
NO_ANSWER = "no_answer"


@dataclass(frozen=True)
class CommandResult:
    """What became of one command: answered (the node ran it, code 0), refused (by the deny list
    or another check here, then `sent` is False; or by the node, with its code), or no answer
    within the wait. No answer is not a refusal: the node may have run it."""

    node: str
    command: str
    time: datetime
    outcome: str
    sent: bool
    code: int | None = None
    reason: str = ""
    reply: str = ""
    relay: str = ""  # the name of the node it was sent through, for a node without Wi-Fi
    counter: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.outcome == ANSWERED

    @property
    def summary(self) -> str:
        """One line: the command and what became of it, for the Last command sensor's state."""
        tail = {ANSWERED: "answered", REFUSED: "refused", NO_ANSWER: "no answer"}[self.outcome]
        return f"{self.command}: {tail}"[:255]

    def as_dict(self) -> dict[str, Any]:
        return {
            "node": self.node,
            "command": self.command,
            "time": self.time.isoformat(),
            "outcome": self.outcome,
            "sent": self.sent,
            "code": self.code,
            "code_name": None if self.code is None else commands.code_name(self.code),
            "reason": self.reason,
            "reply": self.reply,
            "relay": self.relay,
        }


def counter_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, int]]:
    """The last command counter per node of one entry."""
    return Store(hass, STORE_VERSION, f"{DOMAIN}.{entry_id}.counters")


class Commander:
    """Sends commands for one config entry, over its hub's connection."""

    def __init__(self, hass: HomeAssistant, hub: LouHub, entry_id: str) -> None:
        self.hass = hass
        self.hub = hub
        self._store = counter_store(hass, entry_id)
        self._counters: dict[str, int] | None = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._pending: dict[tuple[str, int], tuple[Callable[[bytes], dict], asyncio.Future]] = {}
        self._paths: dict[tuple[str, str], tuple[int, bytes] | None] = {}
        # (node, relay): the way the node's last answer came, or None when a direct send gave no answer
        self._pending_lock = threading.Lock()
        self.wait_secs = WAIT_SECS
        self.relay_wait_secs = RELAY_WAIT_SECS
        self.restart_secs = RESTART_SECS

    # -- the counter -----------------------------------------------------------------------------

    async def _load(self) -> dict[str, int]:
        if self._counters is None:
            stored = dict(await self._store.async_load() or {})
            if self._counters is None:  # another command may have loaded them, and counted, meanwhile
                self._counters = stored
        return self._counters

    async def next_counter(self, key: str, now: float) -> int:
        """`max(now, highest known + 1)`, stored before it is used."""
        counters = await self._load()
        node = self.hub.nodes.get(key)
        seen = int(node.extra.get("last_counter") or 0) if node is not None else 0
        counter = max(int(now), int(counters.get(key) or 0) + 1, seen + 1)
        counters[key] = counter
        await self._store.async_save(dict(counters))
        return counter

    # -- sending ---------------------------------------------------------------------------------

    def _result(self, key: str, command: str, outcome: str, sent: bool, **kw: Any) -> CommandResult:
        return CommandResult(node=key, command=command, time=datetime.now(UTC), outcome=outcome, sent=sent, **kw)

    def check(self, key: str, command: str) -> str | None:
        """Why the command will not be sent to this node, or None."""
        node = self.hub.nodes.get(key)
        if node is None:
            return "no such node of yours"
        why = denylist.refusal(command)
        if why is not None:
            return why
        try:
            data = mcc3.command_bytes(" ".join(command.split()))
        except mcc3.SealError as exc:
            return str(exc)
        if node.source == SOURCE_ALIVE:
            return None
        if len(data) > relay.MAX_COMMAND:
            return f"the node has no Wi-Fi, and over the mesh a command is at most {relay.MAX_COMMAND} bytes"
        if denylist.needs_uplink(command):
            return "the node has no Wi-Fi or MQTT, so it does not take this command"
        if relay.pick(self.hub.nodes.values(), node, time.time()) is None:
            if any(relay.pick([other], replace(node, owner=other.owner), time.time()) for other in self.hub.nodes.values()):
                return ("the node is on another command key than your nodes with Wi-Fi, and a relay takes only commands "
                        "for its own key")
            return ("the node has no Wi-Fi, and none of your nodes with Wi-Fi can relay to it now: one must have been "
                    "heard in the last 40 minutes, with its relay set to own or any")
        return None

    async def send(self, key: str, command: str, signer: mcc3.Opener | None = None) -> CommandResult:
        """Check, seal, publish and wait. Returns the result and records it as the node's last.
        The command is signed by the key the node is on, or by `signer` (replace_key's new key).

        A node often restarts before its answer to `reboot` is out, so silence is then judged by its
        next alive message: a higher boot number means that it did restart."""
        command = " ".join((command or "").split())
        node = self.hub.nodes.get(key)
        why = self.check(key, command)
        if why is not None:
            return self._record(self._result(key, command, REFUSED, False, reason=why))
        lock = self._locks.setdefault(key, asyncio.Lock())
        if lock.locked() and node.source != SOURCE_ALIVE:  # minutes each: presses in line would go out long after
            return self._result(key, command, REFUSED, False,
                                reason="another command to this node is still waiting for its answer, for two minutes at most")
        async with lock:  # one at a time per node: a later counter must not arrive first
            if node.source == SOURCE_ALIVE:
                result = await self._send(key, command, signer or self.hub.signer(key))
            else:
                result = await self._send_relayed(key, command)
        if command == commands.REBOOT and result.outcome == NO_ANSWER and node.source == SOURCE_ALIVE:
            if await self._restarted(key, node.boot):
                result = replace(result, outcome=ANSWERED, reason="", reply="The node has restarted.")
        elif command == commands.REBOOT and result.outcome == NO_ANSWER:
            # A node without Wi-Fi sends no alive message that would tell. Seen on an nRF52 node 2026-12-25.
            result = replace(result, reason=f"{result.reason}. That is usual for a restart: the node restarts before it answers")
        self._learn_relay(result)
        return self._record(result)

    async def _send(self, key: str, command: str, signer: mcc3.Opener) -> CommandResult:
        now = time.time()
        if now < CLOCK_SET_AFTER:
            return self._result(key, command, REFUSED, False, reason="Home Assistant's clock is not set")
        if not self.hub.connected:
            return self._result(key, command, REFUSED, False, reason="not connected to the command broker")
        k_cmd = signer.cmd_key(key)
        counter = await self.next_counter(key, now)
        try:
            payload = signer.seal_command(key, counter, int(now) + TTL_SECS, self.hub.rid, command)
        except mcc3.SealError as exc:
            return self._result(key, command, REFUSED, False, reason=str(exc), counter=counter)
        future: asyncio.Future = self.hass.loop.create_future()
        with self._pending_lock:
            self._pending[(key, counter)] = (lambda payload: mcc3.open_result(k_cmd, payload), future)
        try:
            if not await self.hass.async_add_executor_job(self.hub.hand_over, mcc3.command_topic(key), payload):
                return self._result(
                    key, command, REFUSED, False, reason="the command could not be sent", counter=counter
                )
            try:
                answer = await asyncio.wait_for(asyncio.shield(future), self.wait_secs)
            except TimeoutError:
                reason = f"no answer in {int(self.wait_secs)} s; the node may still have run it"
                # While replace_key runs it says itself what the silence means.
                if not self.hub.rekeying and self.hub.may_have_a_new_key(key, now):
                    reason = (
                        f"no answer in {int(self.wait_secs)} s. The command key was just replaced, so the node probably "
                        "has the new key already. Home Assistant finds it again at its next message, within about "
                        "15 minutes"
                    )
                return self._result(
                    key,
                    command,
                    NO_ANSWER,
                    True,
                    reason=reason,
                    counter=counter,
                )
        finally:
            with self._pending_lock:
                self._pending.pop((key, counter), None)
        if signer.public_key == self.hub.signer(key).public_key:
            self.hub.on_its_key(key)  # a refusal says it as well as an OK: the answer opened
        return self._answered(key, command, answer, counter)

    def _answered(self, key: str, command: str, answer: dict, counter: int, **kw: Any) -> CommandResult:
        """The node's own answer: it ran the command, or refused it."""
        code = answer["code"]
        if code == commands.OK:
            return self._result(key, command, ANSWERED, True, code=code, reply=answer["reply"], counter=counter, **kw)
        return self._result(
            key,
            command,
            REFUSED,
            True,
            code=code,
            reason=f"{commands.code_name(code)}: {commands.code_help(code)}".rstrip(": "),
            reply=answer["reply"],
            counter=counter,
            **kw,
        )

    async def _send_relayed(self, key: str, command: str) -> CommandResult:
        """One request through one relay, which sends it once: along the way the node's last answer came
        through this relay, if there was one. After a direct send without an answer the next is a flood."""
        node = self.hub.nodes.get(key)
        picked = relay.pick(self.hub.nodes.values(), node, time.time()) if node is not None else None
        if picked is None:
            return self._result(key, command, REFUSED, False, reason=self.check(key, command) or "no relay")
        lock = self._locks.setdefault(f"relay {picked[0].key}", asyncio.Lock())
        if lock.locked():  # it has one waiting at a time, for minutes: a line of commands would go out long after
            return self._result(key, command, REFUSED, False,
                                reason=f"{picked[0].name or picked[0].short} is waiting for another node's answer, for two "
                                       "minutes at most; try again then")
        async with lock:
            return await self._forward(key, command, *picked)

    async def _forward(self, key: str, command: str, via, route: int) -> CommandResult:
        name, now = via.name or via.short, time.time()

        def result(outcome: str, sent: bool, **kw: Any) -> CommandResult:
            return self._result(key, command, outcome, sent, relay=name, **kw)

        if now < CLOCK_SET_AFTER:
            return result(REFUSED, False, reason="Home Assistant's clock is not set")
        if not self.hub.connected:
            return result(REFUSED, False, reason="not connected to the command broker")
        signer = self.hub.signer(key)
        way, path_len, path = (key, via.key), 0, b""
        if way in self._paths:
            route = relay.ROUTE_FLOOD if self._paths[way] is None else relay.ROUTE_DIRECT
            path_len, path = self._paths[way] or (0, b"")
        counter = await self.next_counter(key, now)
        forwards = f"relay {via.key}"  # a count of its own: the relay keeps it apart from its commands
        forward_counter = await self.next_counter(forwards, now)
        k_fwd, expiry = signer.forward_key(via.key), int(now) + RELAY_TTL_SECS
        flags = relay.FLAG_ZERO_HOP if route == relay.ROUTE_DIRECT and not path_len & 63 else 0
        try:
            body = signer.seal_request(key, counter, expiry, command, flags)
            payload = relay.seal_forward(
                k_fwd, via.key, forward_counter, expiry, self.hub.rid, key, route, body, path_len, path
            )
        except mcc3.SealError as exc:
            return result(REFUSED, False, reason=str(exc), counter=counter)
        future: asyncio.Future = self.hass.loop.create_future()
        seen_before = threading.Event()

        def opened(raw: bytes) -> dict:
            """MQTT can deliver a forward twice, and the relay answers "replay" to the second copy, often before
            the answer to the first is there. So that one does not count, and the wait goes on."""
            got = relay.open_forward_result(k_fwd, raw)
            if got["status"] == relay.REPLAY and got["counter"] == forward_counter:
                seen_before.set()
                raise mcc3.Refused("replay")
            return got

        with self._pending_lock:
            self._pending[(forwards, forward_counter)] = (opened, future)
        try:
            if not await self.hass.async_add_executor_job(self.hub.hand_over, mcc3.command_topic(via.key), payload):
                return result(REFUSED, False, reason="the command could not be sent", counter=counter)
            got = await asyncio.wait_for(asyncio.shield(future), self.relay_wait_secs)
        except TimeoutError:
            said = "has already seen this request or a newer one" if seen_before.is_set() else "said nothing"
            return result(NO_ANSWER, True, counter=counter,
                          reason=f"the relay {name} {said}, and no answer came in {int(self.relay_wait_secs)} s; "
                                 "the node may still have run it")
        finally:
            with self._pending_lock:
                self._pending.pop((forwards, forward_counter), None)
        if got["status"] == relay.ANSWERED:
            try:
                answer = relay.open_response(signer.cmd_key(key), got["response"])
            except mcc3.Refused:
                answer = None
            if answer is None or answer["counter"] != counter:
                return result(NO_ANSWER, True, counter=counter,
                              reason=f"{name} heard an answer that is not the node's; the node may still have run it")
            if got["path_len"] is not None and len(got["path"]) <= relay.PATH_ROOM:
                self._paths[way] = (got["path_len"], got["path"])
            return self._answered(key, command, answer, counter, relay=name)
        if got["status"] == relay.NO_ANSWER:
            if route == relay.ROUTE_DIRECT:
                self._paths[way] = None
            else:
                self._paths.pop(way, None)
            return result(NO_ANSWER, True, counter=counter,
                          reason=f"{name} sent it and heard no answer in two minutes; the node may still have run it")
        if got["sent"] or got["status"] not in relay.NOT_SENT:
            return result(NO_ANSWER, True, counter=counter,
                          reason=f"{name} answered with status {got['status']}, unknown here; the node may still have run it")
        return result(REFUSED, False, counter=counter, reason=f"{name} did not send it: {relay.NOT_SENT[got['status']]}")

    def _record(self, result: CommandResult) -> CommandResult:
        self.hub.set_last_command(result)
        if result.outcome != ANSWERED:
            _LOGGER.info("%s to %s: %s %s", result.command, result.node[:8], result.outcome, result.reason)
        return result

    # -- what the buttons and the switch do ------------------------------------------------------

    def notify(self, result: CommandResult) -> None:
        """A persistent notification for a press that was refused or not answered."""
        node = self.hub.nodes.get(result.node)
        name = (node.name or node.short) if node is not None else result.node[:8]
        what = "was refused" if result.outcome == REFUSED else "got no answer"
        reply = result.reply.strip()
        why = result.reason
        if reply and reply not in why:  # e.g. "Err - one remote advert per 30 minutes: the next in 12 min"
            why = f"{why} The node said: {reply}" if why else reply
        persistent_notification.async_create(
            self.hass,
            f"`{result.command}` to {name} {what}: {why}",
            title=f"MeshCore: {name}",
            notification_id=f"{DOMAIN}_{result.node}_{result.command}",
        )

    async def press(self, key: str, command: str) -> CommandResult:
        """One command from a button or the switch; a notification unless it was answered."""
        result = await self.send(key, command)
        if not result.ok:
            self.notify(result)
        return result

    async def reboot(self, key: str) -> CommandResult:
        result = await self.send(key, commands.REBOOT)
        if not result.ok and not self.hub.stopped:  # a hub that was stopped meanwhile cannot tell
            self.notify(result)
        return result

    async def _restarted(self, key: str, boot: int) -> bool:
        until = time.monotonic() + self.restart_secs
        while time.monotonic() < until and not self.hub.stopped:
            node = self.hub.nodes.get(key)
            if node is not None and node.boot > boot:
                return True
            await asyncio.sleep(min(1, self.restart_secs / 10))
        return False

    async def read_battery(self, key: str) -> CommandResult:
        result = await self.press(key, commands.READ_BATTERY)
        if result.ok:
            mv = commands.parse_battery_mv(result.reply)
            if mv:
                self.hub.update_node(key, battery_mv=mv)
        return result

    async def refresh(self, key: str) -> CommandResult:
        """The node's counters (`get stats`), its neighbours (`neighbors`) and its relay mode
        (`get relay`); stops at the first that is not answered."""
        result = await self.press(key, commands.STATS)
        if not result.ok:
            return result
        stats = commands.parse_stats(result.reply)
        battery_mv = stats.pop("battery_mv", None)
        self.hub.set_stats(key, {**stats, "stats_time": result.time})
        if battery_mv:
            self.hub.update_node(key, battery_mv=battery_mv)
        result = await self.press(key, commands.NEIGHBOURS)
        if not result.ok:
            return result
        neighbours = commands.parse_neighbours(result.reply)
        self.hub.set_stats(key, {"neighbours": len(neighbours), "neighbour_list": neighbours})
        return await self.press(key, commands.RELAY)

    async def advert(self, key: str) -> CommandResult:
        return await self.press(key, commands.ADVERT)

    async def set_relay(self, key: str, mode: str) -> CommandResult:
        """`set relay off|own|any`. A node that answers `Err` (lou-20 knows no `any`) is shown
        as refused."""
        result = await self.press(key, commands.set_relay(mode))
        if not result.ok:
            return result
        if commands.is_error(result.reply):
            result = self._record(replace(result, outcome=REFUSED, reason=result.reply.strip()))
            self.notify(result)
        return result

    def _learn_relay(self, result: CommandResult) -> None:
        """The relay mode an answered `get relay` or `set relay` tells, whoever sent it."""
        if not result.ok or commands.is_error(result.reply):
            return
        if result.command == commands.RELAY:
            mode = commands.parse_relay_mode(result.reply)
        else:
            mode = next((m for m in commands.RELAY_MODES if result.command == commands.set_relay(m)), None)
        if mode is None:
            return
        if mode != "off":
            self.hub.relay_mode[result.node] = mode
        self.hub.update_node(result.node, relay=mode != "off")

    # -- results (MQTT thread) -------------------------------------------------------------------

    def on_result(self, payload: bytes) -> None:
        """A message on our reply topic: the answer of the pending command it opens for, if any.
        Runs in the MQTT thread; anything that does not open, or answers another counter, is
        dropped."""
        with self._pending_lock:
            pending = list(self._pending.items())
        for (_key, counter), (opened, future) in pending:
            try:
                answer = opened(payload)
            except mcc3.Refused:
                continue
            if answer["counter"] != counter:
                continue
            self.hass.loop.call_soon_threadsafe(_resolve, future, answer)
            return


def _resolve(future: asyncio.Future, answer: dict) -> None:
    if not future.done():
        future.set_result(answer)
