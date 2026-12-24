"""Remote control: the buttons, the relay select, the action, refusals, silence, the deny list
before sending, and the counter. The broker is the stand-in client; the node is played here
with its own seed (the spec's test node), opening what Home Assistant sealed the way the
firmware does and answering on the reply topic named inside. Nothing touches the network."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
import time
from unittest.mock import patch

import pytest

from homeassistant.const import ATTR_ENTITY_ID, STATE_UNKNOWN
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr

from custom_components.meshcore_homeassistant import control
from custom_components.meshcore_homeassistant.const import DOMAIN, KEEP_SECS
from custom_components.meshcore_homeassistant.lou import keys, mcc3

from .conftest import OWNER, OWNER_SEED
from .sealing import alive_payload, announce_entry, node_cmd_key, open_command, seal_result
from .test_hub import ALIVE, ANNOUNCE, NODE, NODE_SEED, SOLAR, SOLAR_SEED
from .test_sensor import _deliver, _entity, _msg, _setup

NOTIFY = "custom_components.meshcore_homeassistant.control.persistent_notification.async_create"


class FakeNode:
    """The node on the far side of the broker: opens each command published to it, checks it
    as the firmware does (signature, counter strictly greater, not expired, its own key) and
    answers from `answers` ({command: (code, reply)}); a command not there gets silence."""

    def __init__(self, hub, answers=None):
        self.hub = hub
        self.answers = dict(answers or {})
        self.heard: list[dict] = []
        self.last_counter = 0
        self.k_cmd = node_cmd_key(NODE_SEED, OWNER)

    def publish(self, topic, payload, qos=0):
        assert topic == f"mcc/cmd/{NODE}" and qos == 1
        got = open_command(NODE_SEED, OWNER, payload)
        assert got["counter"] > self.last_counter, "the node would refuse a replay"
        assert got["expiry"] > time.time() and got["counter"] > 0
        assert mcc3.reply_topic(got["rid"]) == self.hub.reply_topic
        self.last_counter = got["counter"]
        self.heard.append(got)
        if got["command"] in self.answers:
            code, reply = self.answers[got["command"]]
            answer = seal_result(self.k_cmd, got["counter"], code, int(time.time()), got["command"], reply)
            self.hub._on_message(None, None, SimpleNamespace(topic=self.hub.reply_topic, payload=answer.encode(), retain=False))
        return SimpleNamespace(rc=0, wait_for_publish=lambda timeout=None: None, is_published=lambda: True)

    @property
    def commands(self):
        return [h["command"] for h in self.heard]


async def _connected(hass, config_entry, mqtt_client, answers=None, alive=None):
    hub = await _setup(hass, config_entry)
    hub._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=False))
    node = FakeNode(hub, answers)
    mqtt_client.publish.side_effect = node.publish
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, alive or ALIVE)))
    return hub, node


async def _press(hass, key, what):
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: _entity(hass, key, what, "button")}, blocking=True)


async def test_a_wifi_node_gets_all_controls_and_a_node_without_wifi_three_buttons(hass, config_entry, mqtt_client, file_upload_ready):
    hub, _node = await _connected(hass, config_entry, mqtt_client)
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE)))
    for what in ("reboot", "advert", "read_battery", "refresh"):
        assert _entity(hass, NODE, what, "button") is not None
        assert (_entity(hass, SOLAR, what, "button") is None) is (what == "refresh")  # three commands over the mesh
    assert _entity(hass, NODE, "relay", "select") is not None and _entity(hass, SOLAR, "relay", "select") is None
    for what in ("neighbours", "noise_floor", "packets_sent", "last_command"):
        assert hass.states.get(_entity(hass, NODE, what)).state == STATE_UNKNOWN
        assert (_entity(hass, SOLAR, what) is None) is (what != "last_command")


async def test_reboot_is_sealed_to_the_node_and_answered(hass, config_entry, mqtt_client, file_upload_ready):
    _hub, node = await _connected(hass, config_entry, mqtt_client, {"reboot": (0, "OK - reboot")})
    with patch(NOTIFY) as notify:
        await _press(hass, NODE, "reboot")
    assert node.commands == ["reboot"]
    assert not notify.called
    last = hass.states.get(_entity(hass, NODE, "last_command"))
    assert last.state == "reboot: answered"
    assert last.attributes["outcome"] == "answered" and last.attributes["reply"] == "OK - reboot"
    assert last.attributes["code_name"] == "ok" and last.attributes["sent"] is True


async def test_read_battery_now_fills_the_battery(hass, config_entry, mqtt_client, file_upload_ready):
    hub, node = await _connected(hass, config_entry, mqtt_client, {"get sensors": (0, "> batt=3912mV mcu=21.5C")})
    await _press(hass, NODE, "read_battery")
    assert node.commands == ["get sensors"]
    assert hass.states.get(_entity(hass, NODE, "battery_voltage")).state == "3.912"
    # the next alive carries no battery: the reading stays
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, sequence=6))))
    assert hass.states.get(_entity(hass, NODE, "battery_voltage")).state == "3.912"


async def test_refresh_fills_the_counters_and_the_neighbours(hass, config_entry, mqtt_client, file_upload_ready):
    answers = {
        "get relay": (0, "> off"),
        "get stats": (0, "> batt=4100mV up=99s noise=-114 tx=55s rx=253s sent=9065 recv=44345 err=1 rxerr=13 q=0"),
        "neighbors": (0, "3CF80A50:120:-22\n9D41E6B2:5:40"),
    }
    _hub, node = await _connected(hass, config_entry, mqtt_client, answers)
    await _press(hass, NODE, "refresh")
    assert node.commands == ["get stats", "neighbors", "get relay"]
    state = lambda what: hass.states.get(_entity(hass, NODE, what))  # noqa: E731
    assert state("noise_floor").state == "-114" and state("noise_floor").attributes["unit_of_measurement"] == "dBm"
    assert (state("packets_sent").state, state("packets_received").state, state("receive_errors").state) == ("9065", "44345", "13")
    assert state("airtime_tx").state == "55" and state("airtime_rx").state == "253"
    assert state("neighbours").state == "2"
    assert state("neighbours").attributes["neighbours"][0] == {"node": "3CF80A50", "secs_ago": 120, "snr": -5.5}
    assert state("battery_voltage").state == "4.1"
    assert state("last_command").state == "get relay: answered"


async def _select(hass, entity, option):
    await hass.services.async_call("select", "select_option", {ATTR_ENTITY_ID: entity, "option": option}, blocking=True)


async def test_the_relay_select_reads_the_alive_and_sets_off_own_or_any(hass, config_entry, mqtt_client, file_upload_ready):
    answers = {"set relay own": (0, "OK"), "set relay off": (0, "OK"), "set relay any": (0, "OK")}
    hub, node = await _connected(hass, config_entry, mqtt_client, answers)  # flags 0x0A: not relaying
    entity = _entity(hass, NODE, "relay", "select")
    state = hass.states.get(entity)
    assert state.state == "off" and state.attributes["options"] == ["off", "own", "any"]
    for option in ("own", "any", "off"):
        await _select(hass, entity, option)
        assert node.commands[-1] == f"set relay {option}" and hass.states.get(entity).state == option
    # the node's next alive is the truth: relaying, and the mode last set (any) is not known from it
    hub.relay_mode.clear()
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, sequence=6, flags=0x1A))))
    assert hass.states.get(entity).state == STATE_UNKNOWN  # lou-21: own or any
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, sequence=7, flags=0x1A, version="lou-20"))))
    assert hass.states.get(entity).state == "own"  # lou-20 knows no any


async def test_refresh_reads_the_relay_mode(hass, config_entry, mqtt_client, file_upload_ready):
    answers = {"get stats": (0, "> up=1s"), "neighbors": (0, "-none-"),
               "get relay": (0, "> any, forwarded 0, answered 0, refused 0, burst, 9.0 s airtime left, floods today 0 of 100")}
    hub, node = await _connected(hass, config_entry, mqtt_client, answers, alive=dict(ALIVE, flags=0x1A))
    await _press(hass, NODE, "refresh")
    assert node.commands == ["get stats", "neighbors", "get relay"]
    assert hass.states.get(_entity(hass, NODE, "relay", "select")).state == "any"
    assert hass.states.get(_entity(hass, NODE, "neighbours")).state == "0"


async def test_a_relay_value_the_node_does_not_know_is_a_refusal(hass, config_entry, mqtt_client, file_upload_ready):
    hub, node = await _connected(hass, config_entry, mqtt_client, {"set relay any": (0, "Err - use: set relay own|off")})
    entity = _entity(hass, NODE, "relay", "select")
    with patch(NOTIFY) as notify:
        await _select(hass, entity, "any")
    assert hass.states.get(entity).state == "off"
    last = hass.states.get(_entity(hass, NODE, "last_command"))
    assert last.state == "set relay any: refused" and "Err" in last.attributes["reason"]
    assert notify.called


async def test_a_refusal_by_the_node_is_shown_and_notified(hass, config_entry, mqtt_client, file_upload_ready):
    _hub, node = await _connected(hass, config_entry, mqtt_client, {"reboot": (17, "")})
    with patch(NOTIFY) as notify:
        await _press(hass, NODE, "reboot")
    assert node.commands == ["reboot"]
    last = hass.states.get(_entity(hass, NODE, "last_command"))
    assert last.state == "reboot: refused" and last.attributes["code_name"] == "rate-limited"
    assert "rate limit" in last.attributes["reason"]
    notify.assert_called_once()
    assert "was refused" in notify.call_args.args[1] and "rate-limited" in notify.call_args.args[1]


async def test_no_answer_after_the_wait_is_shown_and_notified(hass, config_entry, mqtt_client, file_upload_ready):
    hub, node = await _connected(hass, config_entry, mqtt_client, {})  # the node stays silent
    hub.commander.wait_secs = 0.05
    entity = _entity(hass, NODE, "relay", "select")
    with patch(NOTIFY) as notify:
        await _select(hass, entity, "own")
    assert node.commands == ["set relay own"]
    assert hass.states.get(entity).state == "off"  # nothing confirmed it
    last = hass.states.get(_entity(hass, NODE, "last_command"))
    assert last.state == "set relay own: no answer" and last.attributes["sent"] is True
    assert "got no answer" in notify.call_args.args[1]
    assert not hub.commander._pending


async def _restart(hass, config_entry, mqtt_client, next_alive):
    """The Restart button on a node that never answers; its next alive message comes meanwhile."""
    hub, node = await _connected(hass, config_entry, mqtt_client, {})
    hub.commander.wait_secs, hub.commander.restart_secs = 0.05, 0.5
    with patch(NOTIFY) as notify:
        press = hass.async_create_task(_press(hass, NODE, "reboot"))
        await asyncio.sleep(0.1)
        await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, **next_alive))))
        await press
    assert node.commands == ["reboot"]
    return hass.states.get(_entity(hass, NODE, "last_command")), notify


async def test_a_node_that_restarted_before_its_answer_is_no_failure(hass, config_entry, mqtt_client, file_upload_ready):
    last, notify = await _restart(hass, config_entry, mqtt_client, {"boot": ALIVE["boot"] + 1, "sequence": 1, "uptime": 9})
    assert last.state == "reboot: answered" and last.attributes["reply"] == "The node has restarted."
    assert not last.attributes["reason"]
    notify.assert_not_called()


async def test_a_message_from_the_same_boot_does_not_count_as_a_restart(hass, config_entry, mqtt_client, file_upload_ready):
    last, notify = await _restart(hass, config_entry, mqtt_client, {"sequence": ALIVE["sequence"] + 1})
    assert last.state == "reboot: no answer"
    notify.assert_called_once()


async def test_a_reboot_from_the_action_is_judged_the_same_way_and_never_shows_a_false_no_answer(
    hass, config_entry, mqtt_client, file_upload_ready
):
    hub, _node = await _connected(hass, config_entry, mqtt_client, {})
    hub.commander.wait_secs, hub.commander.restart_secs = 0.05, 0.5
    action = hass.async_create_task(hass.services.async_call(
        DOMAIN, "send_command", {"node": NODE, "command": " reboot"}, blocking=True, return_response=True))
    await asyncio.sleep(0.15)  # the answer is overdue, the node may be starting
    entity = _entity(hass, NODE, "last_command")
    assert "no answer" not in hass.states.get(entity).state
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(
        ALIVE, boot=ALIVE["boot"] + 1, sequence=1))))
    assert (await action)["outcome"] == "answered"
    assert hass.states.get(entity).state == "reboot: answered"


async def test_a_reload_while_a_node_restarts_is_no_failure(hass, config_entry, mqtt_client, file_upload_ready):
    hub, _node = await _connected(hass, config_entry, mqtt_client, {})
    hub.commander.wait_secs, hub.commander.restart_secs = 0.05, 30
    with patch(NOTIFY) as notify:
        press = hass.async_create_task(_press(hass, NODE, "reboot"))
        await asyncio.sleep(0.15)
        await hass.config_entries.async_reload(config_entry.entry_id)
        await asyncio.wait_for(press, 5)
    notify.assert_not_called()


async def test_a_relay_that_was_switched_off_elsewhere_forgets_the_mode(hass, config_entry, mqtt_client, file_upload_ready):
    hub, _node = await _connected(hass, config_entry, mqtt_client, {"set relay any": (0, "OK")})
    entity = _entity(hass, NODE, "relay", "select")
    await hub.commander.set_relay(NODE, "any")
    assert hass.states.get(entity).state == "any"
    for n, (flags, shown) in enumerate([(0x0A, "off"), (0x0A | mcc3.ALIVE_FLAG_RELAY, "unknown")], 1):
        await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(
            ALIVE, version="lou-24", flags=flags, sequence=ALIVE["sequence"] + n))))
        assert hass.states.get(entity).state == shown


async def test_the_relay_mode_is_kept_over_a_reload(hass, config_entry, mqtt_client, file_upload_ready):
    relaying = dict(ALIVE, flags=ALIVE["flags"] | mcc3.ALIVE_FLAG_RELAY)
    hub, _node = await _connected(hass, config_entry, mqtt_client, {"set relay any": (0, "OK")}, alive=relaying)
    entity = _entity(hass, NODE, "relay", "select")
    assert hass.states.get(entity).state == "unknown"
    await _select(hass, entity, "any")
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    after = config_entry.runtime_data
    assert after is not hub and not after.relay_mode
    await _deliver(hass, after, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, relaying)))
    assert hass.states.get(entity).state == "any"


@pytest.mark.parametrize(
    ("command", "answer", "mode"),
    [("get relay", "> any, forwarded 0", "any"), ("set relay own", "OK", "own"), ("set relay any", "Err - use: set relay own|off", None)],
)
async def test_a_relay_command_from_the_action_is_learnt_too(
    hass, config_entry, mqtt_client, file_upload_ready, command, answer, mode
):
    hub, _node = await _connected(hass, config_entry, mqtt_client, {command: (0, answer)})
    await hub.commander.send(NODE, command)
    assert hub.relay_mode.get(NODE) == mode
    assert hass.states.get(_entity(hass, NODE, "relay", "select")).state == (mode or "off")


async def test_the_default_wait_is_twenty_seconds():
    assert control.WAIT_SECS == 20.0


async def test_an_answer_for_another_counter_or_node_is_not_taken(hass, config_entry, mqtt_client, file_upload_ready):
    hub, node = await _connected(hass, config_entry, mqtt_client, {})
    hub.commander.wait_secs = 0.2

    def publish(topic, payload, qos=0):
        got = open_command(NODE_SEED, OWNER, payload)
        other = node_cmd_key("C0C1C2C3C4C5C6C7C8C9CACBCCCDCECFD0D1D2D3D4D5D6D7D8D9DADBDCDDDEDF", OWNER)
        for k, counter in ((node.k_cmd, got["counter"] - 1), (other, got["counter"])):
            answer = seal_result(k, counter, 0, 1, got["command"], "not this")
            hub._on_message(None, None, SimpleNamespace(topic=hub.reply_topic, payload=answer.encode(), retain=False))
        return SimpleNamespace(rc=0, wait_for_publish=lambda timeout=None: None, is_published=lambda: True)

    mqtt_client.publish.side_effect = publish
    result = await hub.commander.send(NODE, "ver")
    assert result.outcome == control.NO_ANSWER


# -- the action ------------------------------------------------------------------------------


async def _action(hass, **data):
    return await hass.services.async_call(DOMAIN, "send_command", data, blocking=True, return_response=True)


async def test_the_action_returns_the_nodes_answer(hass, config_entry, mqtt_client, file_upload_ready):
    _hub, node = await _connected(hass, config_entry, mqtt_client, {"get name": (0, "> SE-JKP-LOUTEST")})
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, NODE)})
    with patch(NOTIFY) as notify:
        response = await _action(hass, device_id=device.id, command="  get   name ")
    assert response["outcome"] == "answered" and response["reply"] == "> SE-JKP-LOUTEST"
    assert response["node"] == NODE and response["command"] == "get name" and response["code"] == 0
    assert not notify.called  # notifications are for button presses
    response = await _action(hass, node=NODE.lower(), command="get name")
    assert response["outcome"] == "answered" and node.commands == ["get name", "get name"]


async def test_the_action_returns_a_refusal(hass, config_entry, mqtt_client, file_upload_ready):
    _hub, node = await _connected(hass, config_entry, mqtt_client, {"set txdelay 9": (14, "")})
    response = await _action(hass, node=NODE, command="set txdelay 9")
    assert response["outcome"] == "refused" and response["code_name"] == "not-allowed" and response["sent"]


@pytest.mark.parametrize("command", ["advert now", "alert x", "set prv.key 00", "erase", "set cmd off", "get wifi.pwd",
                                     "time 123", "set freq 869.6", "a|b", "", "floodscan"])
async def test_the_deny_list_refuses_before_anything_is_sealed_or_sent(
    hass, config_entry, mqtt_client, file_upload_ready, hass_storage, command
):
    hub, _node = await _connected(hass, config_entry, mqtt_client, {})
    with patch.object(mcc3, "seal_command", side_effect=AssertionError("sealed a denied command")):
        response = await _action(hass, node=NODE, command=command)
    assert response["outcome"] == "refused" and response["sent"] is False and response["code"] is None
    assert response["reason"]
    assert not mqtt_client.publish.called
    assert f"{DOMAIN}.{config_entry.entry_id}.counters" not in hass_storage  # no counter spent
    assert hass.states.get(_entity(hass, NODE, "last_command")).attributes["outcome"] == "refused"


async def test_the_action_names_only_a_node_of_yours_that_can_be_reached(hass, config_entry, mqtt_client, file_upload_ready):
    hub, _node = await _connected(hass, config_entry, mqtt_client, {})
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE)))
    response = await _action(hass, node=SOLAR, command="ver")
    assert response["outcome"] == "refused" and "Wi-Fi" in response["reason"] and not response["sent"]
    with pytest.raises(ServiceValidationError):
        await _action(hass, node="AB" * 32, command="ver")
    with pytest.raises(ServiceValidationError):
        await _action(hass, node="4FD099CC", command="ver")
    with pytest.raises(ServiceValidationError):
        await _action(hass, device_id="nope", command="ver")
    assert not mqtt_client.publish.called


async def test_nothing_is_sent_when_not_connected_or_with_hass_clock_unset(hass, config_entry, mqtt_client, file_upload_ready):
    hub, _node = await _connected(hass, config_entry, mqtt_client, {})
    with patch.object(control.time, "time", return_value=1000.0):
        result = await hub.commander.send(NODE, "ver")
    assert result.outcome == control.REFUSED and "clock" in result.reason and not result.sent
    hub.connected = False
    result = await hub.commander.send(NODE, "ver")
    assert result.outcome == control.REFUSED and "not connected" in result.reason
    assert not mqtt_client.publish.called


async def test_two_commands_to_a_wifi_node_take_turns(hass, config_entry, mqtt_client, file_upload_ready):
    """The second waits seconds, not minutes as over the mesh, so it is not refused."""
    hub, node = await _connected(hass, config_entry, mqtt_client, {"get name": (0, "> a")})
    hub.commander.wait_secs = 0.2
    first = hass.async_create_task(hub.commander.send(NODE, "ver"))
    await asyncio.sleep(0.05)
    assert (await hub.commander.send(NODE, "get name")).ok
    assert (await first).outcome == control.NO_ANSWER and node.commands == ["ver", "get name"]


async def test_a_command_the_client_has_no_room_for(hass, config_entry, mqtt_client, file_upload_ready):
    hub, _node = await _connected(hass, config_entry, mqtt_client, {})
    mqtt_client.publish.side_effect = lambda *a, **k: SimpleNamespace(rc=15)
    result = await hub.commander.send(NODE, "ver")
    assert result.outcome == control.REFUSED and not result.sent and "could not be sent" in result.reason


async def test_a_command_the_broker_has_not_confirmed_may_still_run(hass, config_entry, mqtt_client, file_upload_ready):
    """The client keeps it when the connection breaks (rc 4) and sends it when it is back, so it is never
    "not sent": its answer counts, and silence is no refusal."""
    hub, node = await _connected(hass, config_entry, mqtt_client, {"ver": (0, "lou-24")})

    def unconfirmed(*args, **kw):
        node.publish(*args, **kw)
        return SimpleNamespace(rc=4, is_published=lambda: False)

    mqtt_client.publish.side_effect = unconfirmed
    assert (await hub.commander.send(NODE, "ver")).reply == "lou-24"
    hub.commander.wait_secs = 0.01
    result = await hub.commander.send(NODE, "get name")
    assert (result.outcome, result.sent) == (control.NO_ANSWER, True) and "may still have run it" in result.reason


# -- the counter -----------------------------------------------------------------------------


async def test_counters_rise_strictly_and_are_stored_before_sending(hass, config_entry, mqtt_client, file_upload_ready, hass_storage):
    hub, node = await _connected(hass, config_entry, mqtt_client, {"ver": (0, "lou-21")})
    key = f"{DOMAIN}.{config_entry.entry_id}.counters"
    stored_at_publish = []
    publish = node.publish

    def spy(topic, payload, qos=0):
        stored_at_publish.append(hass_storage[key]["data"][NODE])
        return publish(topic, payload, qos)

    mqtt_client.publish.side_effect = spy
    with patch.object(control.time, "time", return_value=1795000000.5):
        for _ in range(3):  # three in one second
            assert (await hub.commander.send(NODE, "ver")).ok
    counters = [h["counter"] for h in node.heard]
    assert counters == [1795000000, 1795000001, 1795000002]
    assert stored_at_publish == counters


async def test_the_counter_passes_what_mccontrol_sent_as_the_alive_tells(hass, config_entry, mqtt_client, file_upload_ready):
    """mccontrol sent the node a counter ahead of our clock; the alive says so, and ours goes above it."""
    ahead = int(time.time()) + 5000
    hub, node = await _connected(hass, config_entry, mqtt_client, {"ver": (0, "x")}, alive=dict(ALIVE, last_counter=ahead))
    assert (await hub.commander.send(NODE, "ver")).ok
    assert node.heard[0]["counter"] == ahead + 1


async def test_the_counter_survives_a_restart(hass, config_entry, mqtt_client, file_upload_ready, hass_storage):
    ahead = int(time.time()) + 5000
    hass_storage[f"{DOMAIN}.{config_entry.entry_id}.counters"] = {
        "version": control.STORE_VERSION, "minor_version": 1, "key": f"{DOMAIN}.{config_entry.entry_id}.counters",
        "data": {NODE: ahead},
    }
    hub, node = await _connected(hass, config_entry, mqtt_client, {"ver": (0, "x")})
    assert (await hub.commander.send(NODE, "ver")).ok
    assert node.heard[0]["counter"] == ahead + 1


async def test_the_owner_key_never_reaches_the_broker(hass, config_entry, mqtt_client, file_upload_ready):
    _hub, node = await _connected(hass, config_entry, mqtt_client, {"ver": (0, "x")})
    await _action(hass, node=NODE, command="ver")
    topic, payload = mqtt_client.publish.call_args.args[:2]
    seen = topic + payload + "".join(str(c) for c in mqtt_client.username_pw_set.call_args.args)
    assert OWNER_SEED.upper() not in seen.upper() and OWNER not in seen
    assert keys.public_key_hex(OWNER_SEED) not in seen


async def test_the_advert_button_and_the_nodes_30_minute_limit(hass, config_entry, mqtt_client, file_upload_ready):
    """lou-21 admits one remote advert per 30 minutes; above it the node answers rate-limited with
    its own reason, which the notification shows. A lou-20 node answers not-allowed."""
    limit = "Err - one remote advert per 30 minutes: the next in 12 min"
    _hub, node = await _connected(hass, config_entry, mqtt_client, {"advert": (0, "OK - Advert sent")})
    with patch(NOTIFY) as notify:
        await _press(hass, NODE, "advert")
    assert node.commands == ["advert"] and not notify.called
    assert hass.states.get(_entity(hass, NODE, "last_command")).state == "advert: answered"
    node.answers["advert"] = (17, limit)
    with patch(NOTIFY) as notify:
        await _press(hass, NODE, "advert")
    text = notify.call_args.args[1]
    assert "was refused" in text and "rate-limited" in text and limit in text
    node.answers["advert"] = (14, "")
    with patch(NOTIFY) as notify:
        await _press(hass, NODE, "advert")
    assert "not-allowed" in notify.call_args.args[1]
    assert node.commands == ["advert"] * 3


@pytest.mark.parametrize(
    ("asked_ago", "heard_after", "said"),
    [
        (60, False, True),  # asked with a new key, and silent since
        (3590, False, True),  # late in the hour, with 10 s for a slow test run
        (3601, False, False),  # an hour on, an offer it did not take has lapsed
        (60, True, False),  # heard after it was asked: it is where we think it is
        (None, False, False),  # never asked, whatever key was replaced
        (-60, False, False),  # the clock was set back: nothing is claimed
    ],
)
async def test_silence_after_a_key_replacement_says_where_the_node_probably_is(
    hass, config_entry, mqtt_client, file_upload_ready, asked_ago, heard_after, said
):
    now = int(time.time())
    clock = now - 10 if heard_after else now - 7200
    hub, _node = await _connected(hass, config_entry, mqtt_client, alive=dict(ALIVE, clock=clock))
    hub.commander.wait_secs = 0.01
    hub.kept_until[hub.nodes[NODE].owner] = now + KEEP_SECS  # its key was replaced just now
    if asked_ago is not None:
        hub.asked[NODE] = now - asked_ago
    result = await hub.commander.send(NODE, "get name")
    assert result.outcome == "no_answer" and result.sent
    assert ("probably has the new key" in result.reason) is said
    assert ("the node may still have run it" in result.reason) is not said


async def test_a_node_that_answers_on_its_key_is_not_said_to_have_another(hass, config_entry, mqtt_client, file_upload_ready):
    hub, _node = await _connected(hass, config_entry, mqtt_client, {"get name": (0, "> Hill")},
                                  alive=dict(ALIVE, clock=int(time.time()) - 7200))
    hub.asked[NODE] = time.time()
    assert hub.may_have_a_new_key(NODE, time.time())
    assert (await hub.commander.send(NODE, "get name")).outcome == "answered"
    assert not hub.may_have_a_new_key(NODE, time.time())


async def test_a_refusal_shows_where_the_node_is_too_and_it_is_remembered(hass, config_entry, mqtt_client, file_upload_ready):
    """An answer that says no opened with the key we think the node is on. A reload within the hour must not
    bring "probably has the new key" back; another node that was asked keeps it."""
    hub, _node = await _connected(hass, config_entry, mqtt_client, {"get name": (17, "50 an hour")},
                                  alive=dict(ALIVE, clock=int(time.time()) - 7200))
    other, now = "CD" * 32, time.time()
    hub.asked = {NODE: now, other: now}
    hass.config_entries.async_update_entry(config_entry, data={**config_entry.data, "asked": dict(hub.asked)})
    assert (await hub.commander.send(NODE, "get name")).outcome == "refused"
    assert not hub.may_have_a_new_key(NODE, now)
    assert set(config_entry.data["asked"]) == {other}
    await hass.config_entries.async_reload(config_entry.entry_id)
    assert set(config_entry.runtime_data.asked) == {other}


async def test_silence_does_not_show_where_the_node_is(hass, config_entry, mqtt_client, file_upload_ready):
    hub, _node = await _connected(hass, config_entry, mqtt_client, alive=dict(ALIVE, clock=int(time.time()) - 7200))
    hub.commander.wait_secs = 0.01
    hub.asked[NODE] = time.time()
    await hub.commander.send(NODE, "get name")
    assert set(hub.asked) == {NODE}


async def test_a_node_without_a_clock_or_not_known_gets_no_wrong_promise(hass, config_entry, mqtt_client, file_upload_ready):
    hub, _node = await _connected(hass, config_entry, mqtt_client)
    now = time.time()
    hub.asked = {NODE: now, "CD" * 32: now}
    assert not hub.may_have_a_new_key("CD" * 32, now)
    hub.nodes[NODE] = replace(hub.nodes[NODE], last_heard=None)  # a kept message whose node had no clock
    assert hub.may_have_a_new_key(NODE, now)
