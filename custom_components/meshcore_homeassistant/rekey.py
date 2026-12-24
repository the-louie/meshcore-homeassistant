"""Replacing the owner's command key on every reachable node, in one action (W-69, item 7).

mccontrol-spec `docs/protocol.md` section 13, as mccontrol-cli's `rekey.py` does it per node,
made autonomous:

1. A new seed is drawn here. It is never logged, shown or returned. Before any node is asked,
   its backup file (5) is written, a store of its own has it on disk, and the entry keeps it beside
   the key in use: a node can take the new key without its answer coming back, and Home Assistant
   can stop halfway, also in the second before it saves the entry.
2. One node at a time, each node with Wi-Fi gets `rekey <new public key>` signed by the key it
   is on; the new key then waits on the node for 60 minutes. A harmless command (`ver`) signed
   by the new key follows: it completes the takeover, and its answer must open under the new
   keys. A confirm without an answer says nothing: the node's next alive message under the new key
   shows that it moved. Without one it can be on either key, and both are kept (an offer not taken
   lapses in 60 minutes). If the first node is not known to have moved, nothing more is tried.
3. Each moved node is verified by its next alive message opening under the new key.
4. Once at least one node moved, the new key becomes the entry's key. The replaced key is
   kept for the nodes still on it (nodes without Wi-Fi, which have no relay in this beta;
   nodes that failed or did not answer; nodes not seen yet) for 30 days at least, and after
   that dropped only when no node has been seen on it. The owner's node book follows the key:
   after the reload it is read on the new key's book ID, finds nothing there, and is written
   there (the old ID's copy is left to the server's 180-day expiry).
5. The new key is handed to the owner as an mccontrol key backup file, sealed with the
   passphrase given to the action, at a random URL under /local that is deleted after 24 hours.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import secrets
import time
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from .const import CONF_ASKED, CONF_OLD_KEYS, CONF_PUBLIC_KEY, CONF_SEED, DOMAIN, KEEP_SECS, SOURCE_ALIVE
from .control import ANSWERED, NO_ANSWER
from .lou import keyfile, keys, mcc3

if TYPE_CHECKING:
    from . import LouConfigEntry

_LOGGER = logging.getLogger(__name__)

CONFIRM_COMMAND = "ver"
ALIVE_WAIT_SECS = 75.0  # a new alive follows the takeover within 5 to 60 s (section 13)
BACKUP_DIR = "www"
BACKUP_PREFIX = "meshcore-key-"
BACKUP_LIFETIME_SECS = 24 * 3600

MOVED = "moved"
NOT_REACHABLE = "not_reachable"
FAILED = "failed"
NOT_TRIED = "not_tried"


class RekeyError(Exception):
    """The action could not start. Never carries a key."""


@dataclass
class NodeOutcome:
    node: str
    name: str
    result: str
    reason: str = ""
    verified: bool = False
    either: bool = False  # it may have taken the new key: its answer to the confirm never came

    def as_dict(self) -> dict[str, Any]:
        return {"node": self.node, "name": self.name, "result": self.result, "reason": self.reason,
                "verified": self.verified}


def key_text(public_hex: str) -> str:
    """A public key as `rekey` takes it: 43 base64url characters."""
    return base64.urlsafe_b64encode(bytes.fromhex(public_hex)).decode("ascii").rstrip("=")


async def _move(hub, opener: mcc3.Opener, key: str, name: str) -> NodeOutcome:
    """Offer the new key to one node with the key it is on, then confirm with the new key."""
    commander = hub.commander
    offered = await commander.send(key, f"rekey {key_text(opener.public_key)}")
    if offered.outcome == NO_ANSWER or not offered.sent:
        return NodeOutcome(key, name, NOT_REACHABLE, f"the rekey: {offered.reason}")
    if offered.outcome != ANSWERED:
        return NodeOutcome(key, name, FAILED, f"the rekey was refused: {offered.reason}")
    if offered.reply.strip().lstrip(">").strip().lower().startswith("err"):
        return NodeOutcome(key, name, FAILED, f"the rekey was refused: {offered.reply.strip()}")
    waiter = hub.waiter(key, opener.public_key)
    hub.asked[key] = asked = time.time()
    try:
        confirmed = await commander.send(key, CONFIRM_COMMAND, signer=opener)
        if confirmed.counter is None:  # refused before it was sealed; past that the client may send it yet
            hub.asked.pop(key, None)
            return NodeOutcome(key, name, FAILED, f"the new key was offered but not used: {confirmed.reason}. "
                                                  "The node stays on its key; the offer lapses in 60 minutes.")
        hub.asked[key] = asked  # a command that waited for its turn may have been answered on the old key
        try:
            await asyncio.wait_for(waiter.wait(), ALIVE_WAIT_SECS)
            verified = True
        except TimeoutError:
            verified = False
    finally:
        hub.drop_waiter(key, opener.public_key)
    if confirmed.outcome != ANSWERED and not verified:
        return NodeOutcome(
            key, name, FAILED,
            f"the node took the offer but did not answer the new key ({confirmed.reason}). It can be on either key "
            "and Home Assistant keeps both; an offer it did not take lapses in 60 minutes.",
            either=True,
        )
    reason = "" if verified else (
        f"its answer opened under the new key, but no alive message under it came in {int(ALIVE_WAIT_SECS)} s"
    )
    if verified:  # not "probably" any more; until then the broker's kept alive message is on the old key
        hub.asked.pop(key, None)
    return NodeOutcome(key, name, MOVED, reason, verified)


async def replace_key(hass: HomeAssistant, entry: LouConfigEntry, passphrase: str) -> dict[str, Any]:
    hub = entry.runtime_data
    if not passphrase:
        raise RekeyError("a passphrase for the new key's backup file is needed")
    if getattr(hub, "rekeying", False):
        raise RekeyError("a key replacement is already running")
    replaced = False
    hub.rekeying = True
    hub.asked = {}
    seed = secrets.token_hex(32)
    opener = mcc3.Opener(seed)
    try:
        backup = await hass.async_add_executor_job(keyfile.seal, seed, passphrase)
        outcomes: list[NodeOutcome] = []
        wifi = sorted(
            (n for n in hub.nodes.values() if n.source == SOURCE_ALIVE),
            key=lambda n: ((n.name or n.short).lower(), n.key),
        )
        public = opener.public_key
        url = None
        if wifi:
            try:
                url = await hass.async_add_executor_job(_write_backup, hass, backup)
            except OSError as exc:
                raise RekeyError(f"the key backup file could not be written ({exc.strerror}); no node was asked") from None
            _schedule_delete(hass, _backup_path(hass, url))
            until = time.time() + KEEP_SECS
            offered = {"public": public, "seed": seed, "kept_until": int(until)}
            await offer_store(hass, entry.entry_id).async_save(offered)
            if await offer_store(hass, entry.entry_id).async_load() != offered:  # a full disk is only logged
                await hass.async_add_executor_job(_unlink, _backup_path(hass, url))
                raise RekeyError("the new key could not be saved; no node was asked")
            hub.offer_key(opener, until)
            keep_keys(hass, entry, hub)
        stopped = False
        for i, node in enumerate(wifi):
            name = node.name or node.short
            if stopped:
                outcomes.append(NodeOutcome(node.key, name, NOT_TRIED, "the first node did not move"))
                continue
            outcome = await _move(hub, opener, node.key, name)
            outcomes.append(outcome)
            if i == 0 and outcome.result != MOVED:
                stopped = True
        for node in hub.nodes.values():
            if node.source != SOURCE_ALIVE:
                outcomes.append(NodeOutcome(node.key, node.name or node.short, NOT_REACHABLE,
                                            "no Wi-Fi: it stays on its key (the relay is a later beta)"))
        moved = {o.node for o in outcomes if o.result == MOVED}
        response: dict[str, Any] = {"key_replaced": bool(moved), "nodes": [o.as_dict() for o in outcomes]}
        if not moved:
            if any(o.either for o in outcomes):
                response.update(new_key_kept=public, backup_url=url)
                keep_keys(hass, entry, hub)  # with who was asked
                _notify(hass, entry, outcomes, public, url, replaced=False)
                return response
            if url is not None:
                hub.withdraw_key(public)
                keep_keys(hass, entry, hub)
                await offer_store(hass, entry.entry_id).async_remove()
                await hass.async_add_executor_job(_unlink, _backup_path(hass, url))
            _notify(hass, entry, outcomes, None, None)
            return response
        now = time.time()
        old_keys = _kept_keys(hub, public, moved, now)
        not_seen = {"count": _not_seen(hub, moved), "result": "stays on the old key",
                    "old_key_kept_until": int(now + KEEP_SECS)}
        hub.on_old_keys_changed = None  # this hub has the old lists: until the reload it must not save them over these
        hass.config_entries.async_update_entry(
            entry,
            title=f"lou nodes of {public[: keys.NODE_HEX_LEN]}",
            unique_id=public,
            data={**entry.data, CONF_SEED: seed, CONF_PUBLIC_KEY: public, CONF_OLD_KEYS: old_keys,
                  CONF_ASKED: dict(hub.asked)},
        )
        response.update(public_key=public, backup_url=url, not_seen=not_seen)
        _notify(hass, entry, outcomes, public, url, not_seen)
        replaced = True
        hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
        return response
    finally:
        hub.rekeying = replaced  # done: this hub has the old key, and the next one comes with the reload


def offer_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The key last offered to the nodes, on disk before the first of them is asked: Home Assistant
    saves the entry a second after a change, and a node can take the key within it."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.offered_key", private=True)


async def restore_offer(hass: HomeAssistant, entry, now: float | None = None) -> None:
    """At the start: an offered key the entry does not have goes back into it. The store goes when
    the key's 30 days are over; the entry decides from then on."""
    store = offer_store(hass, entry.entry_id)
    offered = await store.async_load()
    if not offered:
        return
    now = time.time() if now is None else now
    if now >= offered["kept_until"]:
        await store.async_remove()
        return
    old_keys = entry.data.get(CONF_OLD_KEYS) or {}
    if offered["public"] == entry.data.get(CONF_PUBLIC_KEY) or offered["public"] in old_keys:
        return
    kept = {"seed": offered["seed"], "nodes": [], "kept_until": offered["kept_until"]}
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_OLD_KEYS: {**old_keys, offered["public"]: kept}})


def keep_keys(hass: HomeAssistant, entry, hub) -> None:
    """The keys the hub keeps beside the one in use, and who was asked with a new one, into the entry."""
    data = {k: v for k, v in entry.data.items() if k not in (CONF_OLD_KEYS, CONF_ASKED)}
    if hub.asked:
        data[CONF_ASKED] = dict(hub.asked)
    if old_keys := hub.old_keys():
        data[CONF_OLD_KEYS] = old_keys
    hass.config_entries.async_update_entry(entry, data=data)


def _backup_path(hass: HomeAssistant, url: str) -> Path:
    return Path(hass.config.path(BACKUP_DIR, url.rsplit("/", 1)[1]))


def _kept_keys(hub, new_public: str, moved: set[str], now: float) -> dict[str, dict[str, Any]]:
    """Every replaced key, with the nodes still on it. The key that was in use is kept for
    KEEP_SECS even with no node seen on it, so a node not seen yet (one without Wi-Fi whose
    announce comes later) still opens; a key from before is kept while a node is on it or its
    own time lasts."""
    out: dict[str, dict[str, Any]] = {}
    previous = hub.opener.public_key
    known = [*hub.nodes.values(), *hub.hidden_nodes()]  # one removed from the list still has its key
    for public, opener in hub.openers.items():
        if public == new_public:
            continue
        nodes = {n.key for n in known if n.owner == public} | hub.old_nodes.get(public, set())
        nodes -= moved
        until = now + KEEP_SECS if public == previous else hub.kept_until.get(public, 0)
        if nodes or until > now:
            out[public] = {"seed": opener.seed, "nodes": sorted(nodes), "kept_until": int(until)}
    return out


def _not_seen(hub, moved: set[str]) -> int:
    """Nodes a kept key lists that have sent nothing since Home Assistant started."""
    listed = set().union(*hub.old_nodes.values()) if hub.old_nodes else set()
    return len(listed - set(hub.nodes) - moved)


def _write_backup(hass: HomeAssistant, backup: dict) -> str:
    folder = Path(hass.config.path(BACKUP_DIR))
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{BACKUP_PREFIX}{secrets.token_urlsafe(24)}.json"
    path = folder / name
    path.write_text(json.dumps(backup, indent=1) + "\n", encoding="utf-8")
    path.chmod(0o644)
    return f"/local/{name}"


def _schedule_delete(hass: HomeAssistant, path: Path) -> None:
    @callback
    def _delete(_now) -> None:
        hass.async_add_executor_job(_unlink, path)

    async_call_later(hass, BACKUP_LIFETIME_SECS, _delete)


def _unlink(path: Path) -> None:
    path.unlink(missing_ok=True)


def sweep_backups(hass: HomeAssistant, now: float | None = None) -> None:
    """Delete backup files older than 24 hours: at the start and every hour, since a restart loses
    the timers. Executor."""
    folder = Path(hass.config.path(BACKUP_DIR))
    if not folder.is_dir():
        return
    now = time.time() if now is None else now
    for path in folder.glob(f"{BACKUP_PREFIX}*.json"):
        try:
            if now - path.stat().st_mtime > BACKUP_LIFETIME_SECS:
                path.unlink()
        except OSError:
            continue


def has_backups(hass: HomeAssistant) -> bool:
    """Whether a key backup file is still in the folder. Executor."""
    return any(Path(hass.config.path(BACKUP_DIR)).glob(f"{BACKUP_PREFIX}*.json"))


def _notify(hass: HomeAssistant, entry, outcomes: list[NodeOutcome], public: str | None, url: str | None,
            not_seen: dict | None = None, replaced: bool = True) -> None:
    words = {MOVED: "moved", NOT_REACHABLE: "not reachable", FAILED: "failed", NOT_TRIED: "not tried"}
    lines = [f"- {o.name}: {words[o.result]}" + (f" ({o.reason})" if o.reason else "") for o in outcomes]
    if not_seen is not None:
        lines.append(
            f"- not seen yet: stays on the old key ({not_seen['count']} known to Home Assistant, and any node it "
            "has not seen at all). The old key is kept 30 days, and longer while a node is seen on it."
        )
    if url is None:
        head = "No node moved, so the key is unchanged. Nothing else was changed."
    elif not replaced:
        head = (
            f"The key in use is unchanged, but a node may have taken the new key {public[: keys.NODE_HEX_LEN]}. "
            "Home Assistant keeps the new key for 30 days, and longer if the node shows up on it, and then commands "
            f"the node with it. [Download the new key's backup file]({url}) within 24 hours and keep it: mccontrol "
            "needs it if the node did move. If the link answers 404, restart Home Assistant once and open it again."
        )
    else:
        head = (
            f"The new command key is {public[: keys.NODE_HEX_LEN]}. "
            f"[Download its key backup file]({url}) and import it into mccontrol (`mccontrol key import FILE`, "
            "or the web app's Key page) with the passphrase you gave. **mccontrol cannot command the nodes that "
            "moved until it has this file; without it they are lost to mccontrol.** The link works for 24 hours, "
            "then the file is deleted. If it answers 404, restart Home Assistant once and open it again. "
            "Nodes that did not move stay on the old key, which Home Assistant keeps "
            "until no node uses it."
        )
    persistent_notification.async_create(
        hass, head + "\n\n" + "\n".join(lines), title="MeshCore: command key replaced" if url and replaced else
        "MeshCore: command key not replaced", notification_id=f"{DOMAIN}_{entry.entry_id}_replace_key",
    )
