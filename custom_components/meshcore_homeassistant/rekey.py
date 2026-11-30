"""Replacing the owner's command key on every reachable node, in one action (W-69, item 7).

mccontrol-spec `docs/protocol.md` section 13, as mccontrol-cli's `rekey.py` does it per node,
made autonomous:

1. A new seed is drawn here. It is never logged, shown or returned.
2. One node at a time, each node with Wi-Fi gets `rekey <new public key>` signed by the key it
   is on; the new key then waits on the node for 60 minutes. A harmless command (`ver`) signed
   by the new key follows: it completes the takeover, and its answer must open under the new
   keys. A node that answers the rekey but not the confirm stays on its key (the offer lapses
   in 60 minutes). If the first node does not move, nothing more is tried.
3. Each moved node is verified by its next alive message opening under the new key.
4. Once at least one node moved, the new key becomes the entry's key. A replaced key is kept
   only for the nodes still on it (nodes without Wi-Fi, which have no relay in this beta;
   nodes that failed or did not answer), and dropped once none uses it.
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

from .const import CONF_OLD_KEYS, CONF_PUBLIC_KEY, CONF_SEED, DOMAIN, SOURCE_ALIVE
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
    try:
        confirmed = await commander.send(key, CONFIRM_COMMAND, signer=opener)
        if confirmed.outcome != ANSWERED:
            return NodeOutcome(
                key, name, FAILED,
                f"the node took the offer but did not answer the new key ({confirmed.reason}). It stays on "
                "its key; the offer lapses in 60 minutes.",
            )
        try:
            await asyncio.wait_for(waiter.wait(), ALIVE_WAIT_SECS)
            verified = True
        except TimeoutError:
            verified = False
    finally:
        hub.drop_waiter(key, opener.public_key)
    reason = "" if verified else (
        f"its answer opened under the new key, but no alive message under it came in {int(ALIVE_WAIT_SECS)} s"
    )
    return NodeOutcome(key, name, MOVED, reason, verified)


async def replace_key(hass: HomeAssistant, entry: LouConfigEntry, passphrase: str) -> dict[str, Any]:
    hub = entry.runtime_data
    if not passphrase:
        raise RekeyError("a passphrase for the new key's backup file is needed")
    if getattr(hub, "rekeying", False):
        raise RekeyError("a key replacement is already running")
    hub.rekeying = True
    seed = secrets.token_hex(32)
    opener = mcc3.Opener(seed)
    try:
        backup = await hass.async_add_executor_job(keyfile.seal, seed, passphrase)
        hub.add_opener(opener)
        outcomes: list[NodeOutcome] = []
        wifi = sorted(
            (n for n in hub.nodes.values() if n.source == SOURCE_ALIVE),
            key=lambda n: ((n.name or n.short).lower(), n.key),
        )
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
            hub.remove_opener(opener.public_key)
            _notify(hass, entry, outcomes, None, None)
            return response
        url = await hass.async_add_executor_job(_write_backup, hass, backup)
        _schedule_delete(hass, Path(hass.config.path(BACKUP_DIR, url.rsplit("/", 1)[1])))
        public = opener.public_key
        old_keys = _kept_keys(hub, public, moved)
        hass.config_entries.async_update_entry(
            entry,
            title=f"lou nodes of {public[: keys.NODE_HEX_LEN]}",
            unique_id=public,
            data={**entry.data, CONF_SEED: seed, CONF_PUBLIC_KEY: public, CONF_OLD_KEYS: old_keys},
        )
        response.update(public_key=public, backup_url=url)
        _notify(hass, entry, outcomes, public, url)
        hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
        return response
    finally:
        hub.rekeying = False


def _kept_keys(hub, new_public: str, moved: set[str]) -> dict[str, dict[str, Any]]:
    """Every replaced key some node is still on, with those nodes: the key that was in use and
    any kept from before. A key no node is on is not kept."""
    out: dict[str, dict[str, Any]] = {}
    for public, opener in hub.openers.items():
        if public == new_public:
            continue
        nodes = {n.key for n in hub.nodes.values() if n.owner == public} | hub.old_nodes.get(public, set())
        nodes -= moved
        nodes -= {n.key for n in hub.nodes.values() if n.owner and n.owner != public}
        if nodes:
            out[public] = {"seed": opener.seed, "nodes": sorted(nodes)}
    return out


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
    """Delete backup files older than 24 hours (a restart loses the timers). Executor."""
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


def _notify(hass: HomeAssistant, entry, outcomes: list[NodeOutcome], public: str | None, url: str | None) -> None:
    words = {MOVED: "moved", NOT_REACHABLE: "not reachable", FAILED: "failed", NOT_TRIED: "not tried"}
    lines = [f"- {o.name}: {words[o.result]}" + (f" ({o.reason})" if o.reason else "") for o in outcomes]
    if url is None:
        head = "No node moved, so the key is unchanged. Nothing else was changed."
    else:
        head = (
            f"The new command key is {public[: keys.NODE_HEX_LEN]}. "
            f"[Download its key backup file]({url}) and import it into mccontrol (`mccontrol key import FILE`, "
            "or the web app's Key page) with the passphrase you gave. **mccontrol cannot command the nodes that "
            "moved until it has this file; without it they are lost to mccontrol.** The link works for 24 hours, "
            "then the file is deleted. Nodes that did not move stay on the old key, which Home Assistant keeps "
            "until no node uses it."
        )
    persistent_notification.async_create(
        hass, head + "\n\n" + "\n".join(lines), title="MeshCore: command key replaced" if url else
        "MeshCore: command key not replaced", notification_id=f"{DOMAIN}_{entry.entry_id}_replace_key",
    )
