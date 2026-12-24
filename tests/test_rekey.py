"""replace_key: a new key, offered and confirmed on each node with Wi-Fi one at a time, verified
by the node's new alive, stored with the old key kept for the nodes that did not move, and handed
over as an mccontrol key backup file. The nodes are played here with the spec's test seeds; they
follow protocol.md section 13 (the offer waits, a command of the waiting key takes over)."""

from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
import functools
import json
import logging
from pathlib import Path
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from homeassistant.util import dt as dt_util
import voluptuous as vol

from custom_components.meshcore_homeassistant import rekey
from custom_components.meshcore_homeassistant.hub import LouHub
from custom_components.meshcore_homeassistant.const import CONF_OLD_KEYS, CONF_PUBLIC_KEY, CONF_SEED, DOMAIN
from custom_components.meshcore_homeassistant.lou import keyfile, keys, mcc3

from .conftest import OWNER, OWNER_SEED
from .sealing import announce_entry, node_cmd_key, open_command, seal_alive, seal_result
from .test_hub import ALIVE, ANNOUNCE, NODE, NODE_SEED, SOLAR, SOLAR_SEED, catcher
from .test_sensor import _deliver, _entity, _msg, _setup

NODE2_SEED = "D0D1D2D3D4D5D6D7D8D9DADBDCDDDEDFE0E1E2E3E4E5E6E7E8E9EAEBECEDEEEF"
NODE2 = keys.public_key_hex(NODE2_SEED)
PASSPHRASE = "korrekt häst batteri"
NOTIFY = "custom_components.meshcore_homeassistant.rekey.persistent_notification.async_create"
FAST_SEAL = functools.partial(keyfile.seal, iterations=1000)


def alive_from_node(node_seed: str, owner_public: str, fields: dict) -> str:
    """What the node publishes on mcc/alive/<KEY>: sealed to the key it is on, from its side."""
    node = keys.public_key_hex(node_seed)
    return seal_alive(mcc3.alive_key(keys.shared_secret(node_seed, owner_public), node), fields, bytes(12))


class Node:
    """One node with Wi-Fi as protocol.md section 13 has it. `rekey` (signed by the key in use)
    answers OK and makes the new key wait; a command that does not open under the key in use is
    tried under the waiting key, and if it is one, the waiting key takes over, the command runs,
    its answer is sealed under the new keys and a new alive follows (unless `alive_after`
    is False). `silent` lists commands that get no answer."""

    def __init__(self, seed, owner=OWNER, name="node", silent=(), refuse=None, alive_after=True, lose_new=False):
        self.seed, self.key, self.owner, self.name = seed, keys.public_key_hex(seed), owner, name
        self.waiting = None
        self.silent, self.refuse, self.alive_after = set(silent), dict(refuse or {}), alive_after
        self.lose_new = lose_new  # what the new key signs never reaches the node
        self.last_counter = 0
        self.sequence = 5
        self.heard: list[tuple[str, str]] = []  # (command, owner key that signed it)

    def alive(self) -> str:
        self.sequence += 1
        return alive_from_node(self.seed, self.owner, dict(ALIVE, name=self.name, sequence=self.sequence))

    def receive(self, hub, payload):
        try:
            got, signer = open_command(self.seed, self.owner, payload), self.owner
        except mcc3.Refused:
            if self.waiting is None or self.lose_new:
                return  # not ours: silent, as the node is
            try:
                got, signer = open_command(self.seed, self.waiting, payload), self.waiting
            except mcc3.Refused:
                return
            self.owner, self.waiting = self.waiting, None  # the takeover
            took_over = True
        else:
            took_over = False
        assert got["counter"] > self.last_counter and got["expiry"] > time.time()
        self.last_counter = got["counter"]
        command = got["command"]
        self.heard.append((command, signer))
        if took_over and self.alive_after:
            alive = SimpleNamespace(topic=f"mcc/alive/{self.key}", payload=self.alive().encode(), retain=True)
        else:
            alive = None
        if command in self.silent or command.split()[0] in self.silent:
            if alive is not None:
                hub._on_message(None, None, alive)
            return
        code, reply = self.refuse.get(command.split()[0], (0, "OK"))
        if command.startswith("rekey ") and code == 0 and not reply.startswith("Err"):
            raw = base64.urlsafe_b64decode(command[6:] + "=")
            self.waiting = raw.hex().upper()
            reply = "OK - the new key waits 60 minutes"
        elif command == "ver":
            reply = "lou-21"
        answer = seal_result(node_cmd_key(self.seed, self.owner), got["counter"], code, int(time.time()), command, reply)
        hub._on_message(None, None, SimpleNamespace(topic=hub.reply_topic, payload=answer.encode(), retain=False))
        if alive is not None:
            hub._on_message(None, None, alive)


class Broker:
    def __init__(self, hub, *nodes):
        self.hub, self.nodes = hub, {n.key: n for n in nodes}

    def publish(self, topic, payload, qos=0, retain=False):
        if topic.startswith("mcc/cmd/"):  # the owner's node book goes past here too
            self.nodes[topic.rsplit("/", 1)[1]].receive(self.hub, payload)
        return SimpleNamespace(rc=0, wait_for_publish=lambda timeout=None: None, is_published=lambda: True)


@pytest.fixture(autouse=True)
def short_alive_wait():
    """A node here sends its new alive at once; a test that misses it must not hang for 75 s."""
    with patch.object(rekey, "ALIVE_WAIT_SECS", 2.0):
        yield


@pytest.fixture
def config_dir(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    return tmp_path


async def _world(hass, entry, mqtt_client, *nodes, solar=True):
    hub = await _setup(hass, entry)
    hub._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=False))
    mqtt_client.publish.side_effect = Broker(hub, *nodes).publish
    for n in nodes:
        await _deliver(hass, hub, _msg(f"mcc/alive/{n.key}", n.alive()))
    if solar:
        await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE)))
    return hub


async def _replace(hass, passphrase=PASSPHRASE, **data):
    with patch.object(rekey.keyfile, "seal", FAST_SEAL), patch(NOTIFY) as notify:
        response = await hass.services.async_call(
            DOMAIN, "replace_key", {"passphrase": passphrase, **data}, blocking=True, return_response=True
        )
        await hass.async_block_till_done()  # the reload
    return response, notify


def _kept(data, nodes):
    """The entry keeps the old key with these nodes, for 30 days from about now."""
    kept = data[CONF_OLD_KEYS]
    assert set(kept) == {OWNER} and kept[OWNER]["seed"] == OWNER_SEED.lower() and kept[OWNER]["nodes"] == nodes
    assert abs(kept[OWNER]["kept_until"] - (time.time() + rekey.KEEP_SECS)) < 60
    return True


def _by_node(response):
    return {n["node"]: n for n in response["nodes"]}


async def test_every_wifi_node_moves_and_the_old_key_stays_for_the_one_without(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir, caplog
):
    caplog.set_level(logging.DEBUG)
    a, b = Node(NODE_SEED, name="A"), Node(NODE2_SEED, name="B")
    await _world(hass, config_entry, mqtt_client, a, b)
    response, notify = await _replace(hass)

    new = response["public_key"]
    assert response["key_replaced"] and new != OWNER and a.owner == b.owner == new
    got = _by_node(response)
    assert got[NODE]["result"] == got[NODE2]["result"] == "moved" and got[NODE]["verified"] and got[NODE2]["verified"]
    assert got[SOLAR]["result"] == "not_reachable" and "Wi-Fi" in got[SOLAR]["reason"]
    # one node at a time: A's offer and confirm, then B's; the offer by the old key, the confirm by the new
    order = [(c.split()[0], s) for c, s in a.heard + b.heard]
    assert order == [("rekey", OWNER), ("ver", new)] * 2
    assert a.heard[0][0] == f"rekey {rekey.key_text(new)}" and len(rekey.key_text(new)) == 43

    # the entry: the new key in use, the old one kept for the node without Wi-Fi only
    data = config_entry.data
    assert data[CONF_PUBLIC_KEY] == new and keys.public_key_hex(data[CONF_SEED]) == new
    assert config_entry.unique_id == new and config_entry.title.endswith(new[:8])
    assert _kept(data, [SOLAR])
    assert response["not_seen"]["count"] == 0 and response["not_seen"]["result"] == "stays on the old key"

    # the backup file: an mccontrol key backup of the new key, at a random /local URL
    url = response["backup_url"]
    assert url.startswith("/local/meshcore-key-") and url.endswith(".json")
    path = config_dir / "www" / url.rsplit("/", 1)[1]
    assert keyfile.read(path.read_text(), PASSPHRASE) == data[CONF_SEED]
    with pytest.raises(keyfile.KeyFileError):
        keyfile.read(path.read_text(), "wrong")
    text = notify.call_args.args[1]
    assert url in text and "mccontrol" in text and "lost" in text
    assert "not seen yet: stays on the old key (0 known" in text and "30 days" in text

    # never shown or logged: the new seed, nor the old one
    # (the test harness's own storage prints what is saved; Home Assistant's does not)
    logged = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith("pytest_homeassistant"))
    for secret in (data[CONF_SEED], OWNER_SEED):
        for where in (json.dumps(response), text, logged):
            assert secret.lower() not in where.lower()

    # after the reload commands are signed by the new key; the node without Wi-Fi is on the old
    hub = config_entry.runtime_data
    assert hub.opener.public_key == new and set(hub.openers) == {new, OWNER}
    mqtt_client.publish.side_effect = Broker(hub, a, b).publish
    hub._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=False))
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", a.alive()),
                   _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, dict(ANNOUNCE, sequence=3))))
    assert (await hub.commander.send(NODE, "ver")).ok and a.heard[-1] == ("ver", new)
    state = hass.states.get(_entity(hass, NODE, "command_key"))
    assert state.state == new[:8] and state.attributes["in_use"] is True
    solar = hass.states.get(_entity(hass, SOLAR, "command_key"))
    assert solar.state == OWNER[:8] and solar.attributes["in_use"] is False


async def test_the_old_key_is_kept_30_days_then_dropped_if_no_node_is_on_it(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    a = Node(NODE_SEED, name="A")
    await _world(hass, config_entry, mqtt_client, a)
    response, _notify = await _replace(hass)
    new_seed = config_entry.data[CONF_SEED]
    hub = config_entry.runtime_data
    # mccontrol, with the imported key, moves the node without Wi-Fi: its announce opens under the new key
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(
        new_seed, SOLAR_SEED, dict(ANNOUNCE, sequence=9), [catcher(NODE, int(time.time()) + 5, 8, 1)])))
    assert _kept(config_entry.data, [])  # no node on it, but within its 30 days
    assert OWNER in hub.openers
    later = time.time() + rekey.KEEP_SECS + 60
    with patch("custom_components.meshcore_homeassistant.hub.time.time", return_value=later):
        await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", a.alive()))
    assert not config_entry.data.get(CONF_OLD_KEYS)
    assert set(hub.openers) == {response["public_key"]}
    assert config_entry.runtime_data is hub  # no reload for that


async def test_a_node_not_seen_at_the_replacement_still_opens_later_and_keeps_the_old_key(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    """A node without Wi-Fi whose announce had not come when the key was replaced: it is not lost."""
    a = Node(NODE_SEED, name="A")
    await _world(hass, config_entry, mqtt_client, a, solar=False)
    response, notify = await _replace(hass)
    assert _kept(config_entry.data, []) and response["not_seen"]["count"] == 0
    assert "not seen yet: stays on the old key" in notify.call_args.args[1]
    hub = config_entry.runtime_data
    assert OWNER in hub.openers  # after the reload too
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE)))
    assert hub.nodes[SOLAR].owner == OWNER
    assert config_entry.data[CONF_OLD_KEYS][OWNER]["nodes"] == [SOLAR]
    # 30 days on, a node is on it: it stays
    later = time.time() + rekey.KEEP_SECS + 60
    with patch("custom_components.meshcore_homeassistant.hub.time.time", return_value=later):
        await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, dict(ANNOUNCE, sequence=3))))
    assert OWNER in hub.openers and config_entry.data[CONF_OLD_KEYS][OWNER]["nodes"] == [SOLAR]
    # a restart reads the kept key back, and drops nothing that is listed
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert OWNER in config_entry.runtime_data.openers


async def test_a_listed_node_not_seen_since_the_restart_is_counted(hass, config_entry, mqtt_client, file_upload_ready, config_dir):
    """A kept key lists a node Home Assistant has not heard since it started: it is counted as not seen."""
    old = "3132333435363738393A3B3C3D3E3F404142434445464748494A4B4C4D4E4F50"
    old_public = keys.public_key_hex(old)
    hass.config_entries.async_update_entry(config_entry, data={
        **config_entry.data, CONF_OLD_KEYS: {old_public: {"seed": old, "nodes": [SOLAR], "kept_until": 0}}})
    a = Node(NODE_SEED, name="A")
    await _world(hass, config_entry, mqtt_client, a, solar=False)
    response, notify = await _replace(hass)
    assert response["not_seen"]["count"] == 1 and "(1 known" in notify.call_args.args[1]
    assert config_entry.data[CONF_OLD_KEYS][old_public]["nodes"] == [SOLAR]


async def test_the_first_node_not_moving_stops_everything(hass, config_entry, mqtt_client, file_upload_ready, config_dir):
    a, b = Node(NODE_SEED, name="A", silent={"rekey"}), Node(NODE2_SEED, name="B")
    hub = await _world(hass, config_entry, mqtt_client, a, b)
    hub.commander.wait_secs = 0.05
    before = dict(config_entry.data)
    response, notify = await _replace(hass)
    got = _by_node(response)
    assert not response["key_replaced"] and "backup_url" not in response
    assert got[NODE]["result"] == "not_reachable" and got[NODE2]["result"] == "not_tried"
    assert [c for c, _s in b.heard] == []
    assert dict(config_entry.data) == before and config_entry.unique_id == OWNER
    assert not (config_dir / "www").exists() or not list((config_dir / "www").iterdir())
    assert set(config_entry.runtime_data.openers) == {OWNER}
    assert "unchanged" in notify.call_args.args[1]


async def test_a_refused_rekey_on_the_first_node_stops_too(hass, config_entry, mqtt_client, file_upload_ready, config_dir):
    a, b = Node(NODE_SEED, name="A", refuse={"rekey": (14, "")}), Node(NODE2_SEED, name="B")
    await _world(hass, config_entry, mqtt_client, a, b)
    response, _notify = await _replace(hass)
    got = _by_node(response)
    assert got[NODE]["result"] == "failed" and "not-allowed" in got[NODE]["reason"]
    assert got[NODE2]["result"] == "not_tried" and not response["key_replaced"]


async def test_a_node_that_takes_the_offer_but_not_the_confirm_stays_on_the_old_key(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    a, b = Node(NODE_SEED, name="A"), Node(NODE2_SEED, name="B", lose_new=True)
    hub = await _world(hass, config_entry, mqtt_client, a, b, solar=False)
    hub.commander.wait_secs = 0.3
    response, _notify = await _replace(hass)
    new = response["public_key"]
    got = _by_node(response)
    assert got[NODE]["result"] == "moved"
    assert got[NODE2]["result"] == "failed" and "60 minutes" in got[NODE2]["reason"]
    assert b.owner == OWNER and b.waiting == new  # the offer waits on the node, unused
    assert _kept(config_entry.data, [NODE2])
    # after the reload B is still commanded with the old key, A with the new
    hub = config_entry.runtime_data
    b.lose_new = False
    mqtt_client.publish.side_effect = Broker(hub, a, b).publish
    hub._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=False))
    b.waiting = None  # the offer lapsed after 60 minutes
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", a.alive()), _msg(f"mcc/alive/{NODE2}", b.alive()))
    assert (await hub.commander.send(NODE2, "get name")).ok and b.heard[-1] == ("get name", OWNER)
    assert (await hub.commander.send(NODE, "get name")).ok and a.heard[-1] == ("get name", new)


async def test_a_node_whose_confirm_answer_was_lost_is_found_on_the_new_key_by_its_alive(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    """It took over but its answer never came: its new alive opens under the new key, so it moved."""
    a, b = Node(NODE_SEED, name="A"), Node(NODE2_SEED, name="B", silent={"ver"})
    hub = await _world(hass, config_entry, mqtt_client, a, b, solar=False)
    hub.commander.wait_secs = 0.3
    response, _notify = await _replace(hass)
    new = response["public_key"]
    got = _by_node(response)[NODE2]
    assert got["result"] == "moved" and got["verified"] and b.owner == new
    assert NODE2 not in config_entry.data["asked"]  # heard on the new key: silence is only silence
    assert _kept(config_entry.data, [])
    hub = config_entry.runtime_data
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE2}", b.alive()))
    assert hub.nodes[NODE2].owner == new


async def test_a_node_that_moved_without_a_new_alive_is_moved_but_not_verified(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    a = Node(NODE_SEED, name="A", alive_after=False)
    await _world(hass, config_entry, mqtt_client, a, solar=False)
    with patch.object(rekey, "ALIVE_WAIT_SECS", 0.05):
        response, _notify = await _replace(hass)
    got = _by_node(response)[NODE]
    assert got["result"] == "moved" and not got["verified"] and "no alive" in got["reason"]
    # The message the broker keeps is still on the old key, so after a reload that key is used until the
    # node is heard on the new one, and the hint explains the silence.
    assert set(config_entry.data["asked"]) == {NODE} == set(config_entry.runtime_data.asked)
    assert response["key_replaced"] and _kept(config_entry.data, [])


async def test_a_command_that_waited_for_its_turn_does_not_take_the_hint_away(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    """It was asked for while the offer was on its way, so the node answers it before the confirmation, on
    the old key. That says nothing about the key it is on after the confirmation."""
    a = Node(NODE_SEED, name="A", silent={"ver"}, alive_after=False)
    hub = await _world(hass, config_entry, mqtt_client, a, solar=False)
    hub.commander.wait_secs = 0.3
    hand_over, waiting = hub.hand_over, []

    def while_the_offer_is_out(topic, payload):
        if topic.startswith("mcc/cmd/") and not waiting:
            waiting.append(hass.loop.call_soon_threadsafe(
                lambda: waiting.append(hass.async_create_task(hub.commander.send(NODE, "get name")))))
            time.sleep(0.05)  # this is the publishing thread: the command stands in line before the answer
        return hand_over(topic, payload)

    with patch.object(rekey, "ALIVE_WAIT_SECS", 0.05), patch.object(hub, "hand_over", while_the_offer_is_out):
        response, _notify = await _replace(hass)
    assert [command.split()[0] for command, _ in a.heard] == ["rekey", "get", "ver"]
    assert _by_node(response)[NODE]["result"] == "failed" and a.owner != OWNER
    assert set(hub.asked) == {NODE}


async def test_a_refused_confirmation_does_not_say_the_node_is_on_the_old_key(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    """The refusal opened with the new key: silence on the old one is still "probably has the new key"."""
    a = Node(NODE_SEED, name="A", refuse={"ver": (17, "50 an hour")}, alive_after=False)
    hub = await _world(hass, config_entry, mqtt_client, a, solar=False)
    hub.commander.wait_secs = 0.05
    with patch.object(rekey, "ALIVE_WAIT_SECS", 0.05):
        response, _notify = await _replace(hass)
    assert _by_node(response)[NODE]["result"] == "failed" and set(hub.asked) == {NODE}


async def test_the_only_node_may_have_moved_without_a_word_and_is_not_lost(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    """It took the new key, but neither its answer nor an alive message came. Both keys are kept, the
    new one's backup file stays, and the node is commanded with the new key once it is heard on it."""
    a = Node(NODE_SEED, name="A", silent={"ver"}, alive_after=False)
    hub = await _world(hass, config_entry, mqtt_client, a, solar=False)
    hub.commander.wait_secs = 0.05
    with patch.object(rekey, "ALIVE_WAIT_SECS", 0.05):
        response, notify = await _replace(hass)
    new = response["new_key_kept"]
    assert not response["key_replaced"] and a.owner == new != OWNER
    assert _by_node(response)[NODE]["result"] == "failed" and "either key" in _by_node(response)[NODE]["reason"]
    assert config_entry.data[CONF_PUBLIC_KEY] == OWNER and config_entry.data[CONF_SEED].upper() == OWNER_SEED
    kept = config_entry.data[CONF_OLD_KEYS]
    assert set(kept) == {new} and keys.public_key_hex(kept[new]["seed"]) == new
    assert abs(kept[new]["kept_until"] - (time.time() + rekey.KEEP_SECS)) < 60
    path = config_dir / "www" / response["backup_url"].rsplit("/", 1)[1]
    assert keyfile.open_backup(json.loads(path.read_text()), PASSPHRASE).upper() == kept[new]["seed"].upper()
    # While the node has not been heard on it, silence is explained; the replacement's own text is not.
    assert "probably" not in _by_node(response)[NODE]["reason"] and set(hub.asked) == {NODE}
    a.silent = {"get name"}
    assert "probably has the new key" in (await hub.commander.send(NODE, "get name")).reason
    text = notify.call_args.args[1]
    assert response["backup_url"] in text and "may have taken" in text and "unchanged" in text
    assert notify.call_args.kwargs["title"] == "MeshCore: command key not replaced"
    a.silent = set()
    await hass.config_entries.async_reload(config_entry.entry_id)  # as after a restart
    hub = config_entry.runtime_data
    assert set(hub.asked) == {NODE}  # kept over the restart
    hub._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=False))
    mqtt_client.publish.side_effect = Broker(hub, a).publish
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", a.alive()))
    assert (await hub.commander.send(NODE, "get name")).ok and a.heard[-1] == ("get name", new)
    assert config_entry.data[CONF_OLD_KEYS][new]["nodes"] == [NODE]


async def test_the_new_key_is_kept_and_on_file_before_a_node_is_asked(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    a = Node(NODE_SEED, name="A")
    hub = await _world(hass, config_entry, mqtt_client, a, solar=False)
    broker, seen = Broker(hub, a), []

    def publish(topic, payload, **kw):
        if topic.startswith("mcc/cmd/"):
            seen.append((set(config_entry.data.get(CONF_OLD_KEYS, {})), len(list((config_dir / "www").glob("*.json")))))
        return broker.publish(topic, payload, **kw)

    mqtt_client.publish.side_effect = publish
    response, _notify = await _replace(hass)
    assert seen == [({response["public_key"]}, 1)] * 2


async def test_no_node_is_asked_when_the_new_key_cannot_be_saved(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    """Home Assistant only logs a store it could not write, so what was saved is read back."""
    a = Node(NODE_SEED)
    hub = await _world(hass, config_entry, mqtt_client, a, solar=False)
    before = dict(config_entry.data)
    real = Store._async_write_data

    async def full_disk(self, data):
        if "offered_key" in self.key:
            raise WriteError("no space left")
        await real(self, data)

    with patch.object(Store, "_async_write_data", full_disk), pytest.raises(ServiceValidationError):
        await _replace(hass)
    assert a.heard == [] and dict(config_entry.data) == before and set(hub.openers) == {OWNER}
    assert list((config_dir / "www").glob("*.json")) == []


async def test_a_late_alive_before_the_reload_does_not_lose_the_replaced_key(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    """B took the new key without a word. Its alive comes after the entry has the new key and before
    the old hub is stopped: that hub must not save its own list, which has no replaced key."""
    a, b = Node(NODE_SEED, name="A"), Node(NODE2_SEED, name="B", silent={"ver"}, alive_after=False)
    hub = await _world(hass, config_entry, mqtt_client, a, b)
    hub.commander.wait_secs = 0.05
    reload = hass.config_entries.async_reload
    second = []

    async def late(entry_id):
        await asyncio.sleep(0)   # the action has returned
        hub.apply(hub.read(f"mcc/alive/{NODE2}", b.alive().encode(), False))
        second.append(hub.rekeying)   # what refuses a second replacement on it
        return await reload(entry_id)

    with patch.object(rekey, "ALIVE_WAIT_SECS", 0.05), patch.object(hass.config_entries, "async_reload", late):
        await _replace(hass)
    assert second == [True] and not config_entry.runtime_data.rekeying
    assert SOLAR in config_entry.data[CONF_OLD_KEYS][OWNER]["nodes"]
    assert OWNER in config_entry.runtime_data.openers


@pytest.mark.parametrize("removed", [False, True])
async def test_an_old_announce_does_not_drop_the_key_a_node_is_on(hass, removed):
    """The server may still hold an announce from before the node changed key, for a node on the list
    and for one the owner removed. The key was replaced at 1000, and its 30 days are over."""
    seed = "11" * 32
    public = keys.public_key_hex(seed)
    kept = {public: {"seed": seed, "nodes": [NODE], "kept_until": rekey.KEEP_SECS + 1000}}
    hub = LouHub(hass, "e", OWNER_SEED, "22" * 32, old_keys=kept, book_on=False)
    if removed:
        hub.book_doc = {"v": 1, "nodes": {NODE: {"added": 1, "removed": 2, "f": {}}}}
    node = Node(NODE_SEED, owner=public)

    def announce(sequence, *heard):
        catchers = [catcher(SOLAR, t, 8, 1) for t in heard]
        entry = announce_entry(OWNER_SEED, NODE_SEED, dict(ANNOUNCE, sequence=sequence), catchers)
        hub.apply(hub.read(f"mcc/node/{NODE}", entry.encode(), True))

    announce(3)          # nobody says when it was heard
    announce(4, 1000)    # heard before the replacement, or in its second
    assert hub.old_nodes[public] == {NODE}
    assert not hub._drop_unused_keys(time.time() + 10 * rekey.KEEP_SECS), "however long the node is off the air"
    # nor does another replacement drop it: the announce is all this hub has seen of the node
    assert rekey._kept_keys(hub, "AB" * 32, set(), time.time())[public]["nodes"] == [NODE]
    announce(5, 1001)    # heard after it: the node may have moved, and has 30 days to say otherwise
    assert hub.old_nodes[public] == set() and public in hub.openers
    alive = hub.read(f"mcc/alive/{NODE}", node.alive().encode(), True)
    assert alive is not None and alive.owner == public
    hub.apply(alive)
    announce(99, int(time.time()) + 5)
    assert hub.old_nodes[public] == {NODE}, "its alive message beats an announce"
    assert (hub._hidden if removed else hub.nodes)[NODE].owner == public
    node.owner = OWNER   # it really moved: its own alive takes it off, and the key goes 30 days after the announce
    hub.apply(hub.read(f"mcc/alive/{NODE}", node.alive().encode(), True))
    assert hub.old_nodes[public] == set() and public in hub.openers
    assert hub._drop_unused_keys(time.time() + rekey.KEEP_SECS + 60) and public not in hub.openers


class NoReceipt(Broker):
    """The connection drops as the confirm goes out: the client reports no receipt, but it has the
    message in its queue and sends it when it is connected again."""

    def __init__(self, hub, *nodes):
        super().__init__(hub, *nodes)
        self.queued = []

    def publish(self, topic, payload, qos=0, retain=False):
        if topic.startswith("mcc/cmd/") and next(iter(self.nodes.values())).waiting is not None:
            self.queued.append((topic, payload))
            return SimpleNamespace(rc=0, wait_for_publish=lambda timeout=None: None, is_published=lambda: False)
        return super().publish(topic, payload, qos, retain)

    def reconnect(self):
        for topic, payload in self.queued:
            super().publish(topic, payload)


async def test_a_confirm_the_client_sends_later_does_not_lose_the_key(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    a = Node(NODE_SEED, name="A")
    hub = await _world(hass, config_entry, mqtt_client, a, solar=False)
    hub.commander.wait_secs = 0.05
    broker = NoReceipt(hub, a)
    mqtt_client.publish.side_effect = broker.publish
    with patch.object(rekey, "ALIVE_WAIT_SECS", 0.05):
        response, _notify = await _replace(hass)
    new = response["new_key_kept"]
    assert a.owner == OWNER and a.waiting == new and len(broker.queued) == 1
    broker.reconnect()   # the queued confirm arrives, and the node takes the new key
    await hass.async_block_till_done()
    assert a.owner == new and hub.nodes[NODE].owner == new
    assert keys.public_key_hex(config_entry.data[CONF_OLD_KEYS][new]["seed"]) == new
    assert (config_dir / "www" / response["backup_url"].rsplit("/", 1)[1]).exists()


async def test_a_confirm_that_was_never_handed_over_takes_the_offer_back(
    hass, hass_storage, config_entry, mqtt_client, file_upload_ready, config_dir
):
    """The connection is gone before the confirm is sealed: no node can have the new key."""
    a = Node(NODE_SEED, name="A")
    hub = await _world(hass, config_entry, mqtt_client, a, solar=False)
    broker = Broker(hub, a)

    def publish(topic, payload, **kw):
        info = broker.publish(topic, payload, **kw)
        hub.connected = a.waiting is None
        return info

    mqtt_client.publish.side_effect = publish
    response, _notify = await _replace(hass)
    assert not response["key_replaced"] and "new_key_kept" not in response
    assert "offer lapses" in _by_node(response)[NODE]["reason"]
    assert set(hub.openers) == {OWNER} and CONF_OLD_KEYS not in config_entry.data
    assert f"{DOMAIN}.{config_entry.entry_id}.offered_key" not in hass_storage
    assert list((config_dir / "www").glob("*.json")) == []


async def test_the_new_key_survives_a_power_cut_before_the_entry_is_saved(
    hass, hass_storage, config_entry, mqtt_client, file_upload_ready, config_dir
):
    a = Node(NODE_SEED, name="A")
    hub = await _world(hass, config_entry, mqtt_client, a, solar=False)
    broker, on_disk = Broker(hub, a), []
    name = f"{DOMAIN}.{config_entry.entry_id}.offered_key"

    def publish(topic, payload, **kw):
        if topic.startswith("mcc/cmd/"):
            on_disk.append(hass_storage.get(name, {}).get("data", {}).get("public"))
        return broker.publish(topic, payload, **kw)

    mqtt_client.publish.side_effect = publish
    before = dict(config_entry.data)
    response, _notify = await _replace(hass)
    new = response["public_key"]
    assert on_disk == [new, new], "on disk before the offer and before the confirm"
    # what the next start finds: the entry as it was before, and the offered key in its own store
    hass.config_entries.async_update_entry(config_entry, data=before, unique_id=OWNER)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    hub = config_entry.runtime_data
    assert set(hub.openers) == {OWNER, new}
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", a.alive()))
    assert hub.nodes[NODE].owner == new and config_entry.data[CONF_OLD_KEYS][new]["nodes"] == [NODE]


async def test_an_offered_key_from_long_ago_is_not_brought_back(hass, hass_storage, config_entry):
    config_entry.add_to_hass(hass)
    seed = "11" * 32
    offered = {"public": keys.public_key_hex(seed), "seed": seed, "kept_until": 2_000_000_000}
    await rekey.offer_store(hass, config_entry.entry_id).async_save(offered)
    await rekey.restore_offer(hass, config_entry, now=2_000_000_000)
    assert CONF_OLD_KEYS not in config_entry.data
    assert f"{DOMAIN}.{config_entry.entry_id}.offered_key" not in hass_storage
    # one second earlier it still counts, and a second start changes nothing more
    await rekey.offer_store(hass, config_entry.entry_id).async_save(offered)
    await rekey.restore_offer(hass, config_entry, now=1_999_999_999)
    kept = config_entry.data[CONF_OLD_KEYS]
    assert set(kept) == {offered["public"]}
    # a node is found on it meanwhile: the next start must not empty that list
    data = {**config_entry.data, CONF_OLD_KEYS: {offered["public"]: {**kept[offered["public"]], "nodes": [NODE]}}}
    hass.config_entries.async_update_entry(config_entry, data=data)
    await rekey.restore_offer(hass, config_entry, now=1_999_999_999)
    assert dict(config_entry.data) == data


async def test_a_node_removed_from_the_list_keeps_its_key(hass, config_entry, mqtt_client, file_upload_ready, config_dir):
    """The owner can add it back, so a replaced key it is heard on is not dropped after 30 days."""
    a = Node(NODE_SEED, name="A", silent={"ver"}, alive_after=False)
    hub = await _world(hass, config_entry, mqtt_client, a, solar=False)
    hub.commander.wait_secs = 0.05
    with patch.object(rekey, "ALIVE_WAIT_SECS", 0.05):
        response, _notify = await _replace(hass)
    new = response["new_key_kept"]
    hub.book_remove(NODE)
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", a.alive()))
    assert NODE not in hub.nodes and hub.old_nodes[new] == {NODE}
    assert not hub._drop_unused_keys(time.time() + 31 * 24 * 3600) and new in hub.openers
    # and the next replacement keeps it too, though the node is not on the list
    hub.old_nodes[new] = set()
    kept = rekey._kept_keys(hub, "AB" * 32, set(), time.time() + 31 * 24 * 3600)
    assert kept[new]["nodes"] == [NODE]


async def test_no_node_is_asked_when_the_backup_cannot_be_written(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    a = Node(NODE_SEED)
    hub = await _world(hass, config_entry, mqtt_client, a, solar=False)
    before = dict(config_entry.data)
    with patch.object(rekey, "_write_backup", side_effect=OSError(28, "No space left on device")):
        with pytest.raises(ServiceValidationError):
            await _replace(hass)
    assert a.heard == [] and dict(config_entry.data) == before and set(hub.openers) == {OWNER}
    assert not hub.rekeying, "it can be tried again"


async def test_a_backup_left_by_a_restart_is_deleted_within_the_hour(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    import os

    await _world(hass, config_entry, mqtt_client, Node(NODE_SEED), solar=False)
    www = config_dir / "www"
    www.mkdir()
    old, fresh = www / "meshcore-key-a.json", www / "meshcore-key-b.json"
    for p in (old, fresh):
        p.write_text("x")
    day_ago = time.time() - 24 * 3600 - 5
    os.utime(old, (day_ago, day_ago))
    with patch("custom_components.meshcore_homeassistant.beacon_cache", return_value=SimpleNamespace(refresh=AsyncMock())):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=1, seconds=1))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert not old.exists() and fresh.exists()


async def test_the_action_needs_a_passphrase_and_one_key(hass, config_entry, mqtt_client, file_upload_ready, config_dir):
    a = Node(NODE_SEED)
    await _world(hass, config_entry, mqtt_client, a, solar=False)
    with pytest.raises(vol.Invalid):
        await _replace(hass, passphrase="")
    with pytest.raises(ServiceValidationError):
        await _replace(hass, config_entry_id="not-an-entry")
    assert a.heard == []


async def test_backup_files_are_deleted_after_a_day(hass, config_entry, mqtt_client, file_upload_ready, config_dir):
    a = Node(NODE_SEED)
    await _world(hass, config_entry, mqtt_client, a, solar=False)
    response, _notify = await _replace(hass)
    path = config_dir / "www" / response["backup_url"].rsplit("/", 1)[1]
    assert path.exists()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=23))
    await hass.async_block_till_done()
    assert path.exists()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=24, seconds=5))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not path.exists()


def test_a_sweep_deletes_only_old_backup_files(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    www = Path(tmp_path, "www")
    www.mkdir()
    old, fresh, other = www / "meshcore-key-a.json", www / "meshcore-key-b.json", www / "picture.png"
    for p in (old, fresh, other):
        p.write_text("x")
    import os

    day_ago = time.time() - 25 * 3600
    os.utime(old, (day_ago, day_ago))
    os.utime(other, (day_ago, day_ago))
    rekey.sweep_backups(hass)
    assert not old.exists() and fresh.exists() and other.exists()


async def test_deleting_the_entry_takes_its_counters_and_leaves_the_key_file(
    hass, hass_storage, config_entry, mqtt_client, file_upload_ready, config_dir
):
    a = Node(NODE_SEED)
    await _world(hass, config_entry, mqtt_client, a, solar=False)
    response, _notify = await _replace(hass)
    await hass.async_block_till_done()
    counters = f"{DOMAIN}.{config_entry.entry_id}.counters"
    assert counters in hass_storage
    with patch("custom_components.meshcore_homeassistant.persistent_notification.async_create") as told:
        await hass.config_entries.async_remove(config_entry.entry_id)
        await hass.async_block_till_done()
    assert counters not in hass_storage and f"{DOMAIN}.{config_entry.entry_id}.offered_key" not in hass_storage
    assert (config_dir / "www" / response["backup_url"].rsplit("/", 1)[1]).exists(), "it can be the only copy"
    assert "only copy" in told.call_args.args[1] and OWNER_SEED not in told.call_args.args[1]


async def test_deleting_the_entry_without_a_key_file_says_nothing(
    hass, config_entry, mqtt_client, file_upload_ready, config_dir
):
    a = Node(NODE_SEED)
    await _world(hass, config_entry, mqtt_client, a, solar=False)
    with patch("custom_components.meshcore_homeassistant.persistent_notification.async_create") as told:
        await hass.config_entries.async_remove(config_entry.entry_id)
        await hass.async_block_till_done()
    told.assert_not_called()


async def test_the_text_says_what_to_do_about_a_404(hass, config_entry, mqtt_client, file_upload_ready, config_dir):
    a = Node(NODE_SEED)
    await _world(hass, config_entry, mqtt_client, a, solar=False)
    _response, notify = await _replace(hass)
    assert "404, restart Home Assistant" in notify.call_args.args[1]
