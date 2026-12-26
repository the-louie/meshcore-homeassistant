"""Commands to a node without Wi-Fi, through one of the owner's nodes that relays. The relay and
the node behind it are played here with the vectors' seeds: the relay opens the forward and the
node the request inside it, as the firmware does. Nothing touches the network."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.meshcore_homeassistant import control
from custom_components.meshcore_homeassistant.lou import mcc3, relay

from .conftest import OWNER, OWNER_SEED
from .sealing import alive_payload, announce_entry, node_cmd_key, open_forward, open_request, seal_forward_result, seal_response
from .test_control import NOTIFY, _press
from .test_hub import ALIVE, ANNOUNCE, NODE, NODE_SEED, SOLAR, SOLAR_SEED, catcher
from .test_sensor import _deliver, _entity, _msg, _setup


class FakeRelay:
    """`answers` as the node behind the relay gives them; `status` is what the relay says when it is
    not "answered", and `silent` says nothing at all. `path` is the way the answer teaches."""

    def __init__(self, hub, answers):
        self.hub, self.answers = hub, answers
        self.status, self.silent, self.path, self.response = None, False, None, None
        self.replays, self.sent = 0, None  # "replay" said before the answer, and the result's own "sent" byte
        self.forwards: list[dict] = []
        self.heard: list[dict] = []

    def publish(self, topic, payload, qos=0):
        assert topic == f"mcc/cmd/{NODE}" and qos == 1
        got = open_forward(NODE_SEED, OWNER, payload)
        assert got["target"] == SOLAR and mcc3.reply_topic(got["rid"]) == self.hub.reply_topic
        assert 0 < got["expiry"] - time.time() < 200, "the relay refuses more than 300 s ahead of its own clock"
        assert not self.forwards or got["counter"] > self.forwards[-1]["counter"], "the relay would refuse a replay"
        request = open_request(SOLAR_SEED, OWNER, got["body"])
        assert not self.heard or request["counter"] > self.heard[-1]["counter"], "the node would refuse a replay"
        assert request["expiry"] == got["expiry"]
        self.forwards.append(got)
        self.heard.append(request)
        if not self.silent:
            self.answer(got, request)
        return SimpleNamespace(rc=0, wait_for_publish=lambda timeout=None: None, is_published=lambda: True)

    def answer(self, got, request):
        code, reply = self.answers.get(request["command"], (0, "OK"))
        response = self.response or seal_response(node_cmd_key(SOLAR_SEED, OWNER), request["counter"], code, 1795000005, reply)
        status = 0 if self.status is None else self.status
        path = self.path or (0xFF, b"")
        self.say(*[(got["counter"], relay.REPLAY)] * self.replays)
        self.say((got["counter"], status, b"" if status else response, *path, self.sent))

    def say(self, *results):
        for result in results:
            sealed = seal_forward_result(NODE_SEED, OWNER, *result)
            self.hub._on_message(None, None, SimpleNamespace(topic=self.hub.reply_topic, payload=sealed.encode(), retain=False))


async def _bench(hass, config_entry, mqtt_client, answers=None, hops=0, flags=0x1A, caught_by=NODE, ago=60):
    """A relay with Wi-Fi (flag 0x10: it relays), and a node without that it caught `hops` away."""
    now = int(time.time())
    hub = await _setup(hass, config_entry)
    hub._on_connect(mqtt_client, None, None, SimpleNamespace(is_failure=False))
    fake = FakeRelay(hub, answers or {})
    mqtt_client.publish.side_effect = fake.publish
    await _deliver(hass, hub, _msg(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, dict(ALIVE, clock=now - ago, flags=flags))))
    caught = [catcher(caught_by, now - 3600, 22, hops)]
    await _deliver(hass, hub, _msg(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE, caught)))
    return hub, fake


async def test_the_battery_of_a_neighbour_is_read_with_one_transmission_each_way(
    hass, config_entry, mqtt_client, file_upload_ready
):
    _hub, fake = await _bench(hass, config_entry, mqtt_client, {"get sensors": (0, "> batt=3712mV mcu=2.5C")})
    with patch(NOTIFY) as notify:
        await _press(hass, SOLAR, "read_battery")
    assert not notify.called and [h["command"] for h in fake.heard] == ["get sensors"]
    assert (fake.forwards[0]["route"], fake.forwards[0]["path_len"], fake.heard[0]["flags"]) == (0, 0, relay.FLAG_ZERO_HOP)
    assert hass.states.get(_entity(hass, SOLAR, "battery_voltage")).state == "3.712"
    last = hass.states.get(_entity(hass, SOLAR, "last_command"))
    assert last.state == "get sensors: answered" and last.attributes["relay"] == "SE-JKP-LOUTEST"


async def test_a_node_further_away_gets_a_flood_and_then_the_way_its_answer_came(
    hass, config_entry, mqtt_client, file_upload_ready
):
    hub, fake = await _bench(hass, config_entry, mqtt_client, hops=2)
    fake.path = (2, b"\xa1\xb2")
    assert (await hub.commander.send(SOLAR, "ver")).ok
    fake.path = None  # a direct answer teaches nothing new
    assert (await hub.commander.send(SOLAR, "ver")).ok
    fake.status = relay.NO_ANSWER
    assert (await hub.commander.send(SOLAR, "ver")).outcome == "no_answer"
    fake.status = None
    assert (await hub.commander.send(SOLAR, "ver")).ok
    ways = [(f["route"], f["path_len"], f["path"]) for f in fake.forwards]
    assert ways == [(1, 0, b""), (0, 2, b"\xa1\xb2"), (0, 2, b"\xa1\xb2"), (1, 0, b"")]  # forgotten when it gave no answer
    assert {h["flags"] for h in fake.heard} == {0}  # the answer has to travel hops


async def test_an_answer_that_teaches_no_hops_goes_straight_the_next_time(hass, config_entry, mqtt_client, file_upload_ready):
    hub, fake = await _bench(hass, config_entry, mqtt_client, hops=2)
    fake.path = (0, b"")
    for _ in range(2):
        assert (await hub.commander.send(SOLAR, "ver")).ok
    assert [f["route"] for f in fake.forwards] == [1, 0]
    assert fake.heard[1]["flags"] == relay.FLAG_ZERO_HOP


async def test_a_neighbour_that_does_not_answer_gets_a_flood_the_next_time_and_then_straight_again(
    hass, config_entry, mqtt_client, file_upload_ready
):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    fake.status = relay.NO_ANSWER
    for _ in range(3):
        assert (await hub.commander.send(SOLAR, "ver")).outcome == "no_answer"
    assert [(f["route"], f["path_len"]) for f in fake.forwards] == [(0, 0), (1, 0), (0, 0)]


async def test_a_way_too_long_for_a_forward_is_not_kept(hass, config_entry, mqtt_client, file_upload_ready):
    """A result has room for 64 bytes of path, a forward for 57."""
    hub, fake = await _bench(hass, config_entry, mqtt_client, hops=2)
    for hops, route in ((58, 1), (57, 1), (57, 0)):
        fake.path = (hops, bytes(hops))
        assert (await hub.commander.send(SOLAR, "ver")).ok
        assert fake.forwards[-1]["route"] == route


async def test_the_node_refuses_through_the_relay(hass, config_entry, mqtt_client, file_upload_ready):
    hub, _fake = await _bench(hass, config_entry, mqtt_client, {"set name x": (17, "50 an hour")})
    result = await hub.commander.send(SOLAR, "set name x")
    assert (result.outcome, result.sent, result.code, result.reply) == ("refused", True, 17, "50 an hour")


@pytest.mark.parametrize(
    ("status", "outcome", "sent", "says"),
    [
        (1, "no_answer", True, "heard no answer in two minutes; the node may still have run it"),
        (2, "refused", False, "relaying is off on it"),
        (6, "refused", False, "waiting for the answer to another command"),
        (7, "refused", False, "used its airtime"),
        (12, "refused", False, "all it may to this node today"),
        (13, "no_answer", True, "status 13, unknown here; the node may still have run it"),
    ],
)
async def test_what_the_relay_says_is_told_and_nothing_is_sent_again(
    hass, config_entry, mqtt_client, file_upload_ready, status, outcome, sent, says
):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    fake.status = status
    with patch(NOTIFY) as notify:
        result = await hub.commander.advert(SOLAR)
    assert (result.outcome, result.sent, result.relay) == (outcome, sent, "SE-JKP-LOUTEST") and says in result.reason
    assert notify.called and len(fake.forwards) == 1


async def test_a_forward_that_arrived_twice_is_answered_by_its_first_copy(hass, config_entry, mqtt_client, file_upload_ready):
    """MQTT may deliver it again. The relay says "replay" to the copy while the node is still working."""
    hub, fake = await _bench(hass, config_entry, mqtt_client, {"ver": (0, "lou-24")})
    fake.replays = 1
    result = await hub.commander.send(SOLAR, "ver")
    assert (result.outcome, result.reply) == ("answered", "lou-24")


async def test_replay_alone_never_means_not_sent(hass, config_entry, mqtt_client, file_upload_ready):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    fake.status, hub.commander.relay_wait_secs = relay.REPLAY, 0.01
    result = await hub.commander.send(SOLAR, "ver")
    assert (result.outcome, result.sent) == ("no_answer", True) and "already seen this request" in result.reason


async def test_replay_for_an_earlier_forward_says_nothing_about_this_one(hass, config_entry, mqtt_client, file_upload_ready):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    fake.answer = lambda got, _request: fake.say((got["counter"] - 1, relay.REPLAY))
    hub.commander.relay_wait_secs = 0.01
    assert "said nothing" in (await hub.commander.send(SOLAR, "ver")).reason


async def test_a_known_refusal_that_says_it_sent_is_not_a_refusal(hass, config_entry, mqtt_client, file_upload_ready):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    fake.status, fake.sent = 9, 1
    assert (await hub.commander.send(SOLAR, "ver")).outcome == "no_answer"


async def test_a_second_press_while_the_first_waits_is_refused_and_not_put_in_line(
    hass, config_entry, mqtt_client, file_upload_ready
):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    fake.silent, hub.commander.relay_wait_secs = True, 0.2
    first = hass.async_create_task(hub.commander.send(SOLAR, "advert"))
    await asyncio.sleep(0.05)
    second = await hub.commander.send(SOLAR, "advert")
    assert (second.outcome, second.sent) == ("refused", False) and "still waiting" in second.reason
    assert (await first).outcome == "no_answer" and len(fake.forwards) == 1
    fake.silent = False
    assert (await hub.commander.send(SOLAR, "advert")).ok


async def test_a_relay_that_says_nothing(hass, config_entry, mqtt_client, file_upload_ready):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    fake.silent, hub.commander.relay_wait_secs = True, 0.01
    result = await hub.commander.reboot(SOLAR)  # and no waiting for an alive message that never comes
    assert (result.outcome, result.sent) == ("no_answer", True) and "SE-JKP-LOUTEST said nothing, and no answer" in result.reason
    assert "usual for a restart" in result.reason
    silent = await hub.commander.send(SOLAR, "ver")  # said about a restart only
    assert silent.outcome == "no_answer" and "restart" not in silent.reason
    assert not hub.commander._pending and len(fake.forwards) == 2


async def test_an_answer_that_is_not_the_nodes_to_this_command_is_not_believed(hass, config_entry, mqtt_client, file_upload_ready):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    fake.path = (2, b"\xa1\xb2")
    for response in (seal_response(node_cmd_key(SOLAR_SEED, OWNER), 5, 0, 1, "OK"), b"R" + bytes(40)):
        fake.response = response  # an old answer, and one that does not open
        result = await hub.commander.send(SOLAR, "ver")
        assert result.outcome == "no_answer" and "not the node's" in result.reason
    assert not hub.commander._paths  # it teaches no way either


@pytest.mark.parametrize("bench", [{"flags": 0x0A}, {"ago": 41 * 60}])
async def test_without_a_relay_nothing_is_sent_and_the_owner_is_told_what_is_needed(
    hass, config_entry, mqtt_client, file_upload_ready, bench
):
    hub, fake = await _bench(hass, config_entry, mqtt_client, **bench)
    result = await hub.commander.send(SOLAR, "ver")
    assert (result.outcome, result.sent) == ("refused", False) and "can relay to it now" in result.reason
    assert not fake.forwards


async def test_a_node_on_another_key_than_the_relay_is_told_apart(hass, config_entry, mqtt_client, file_upload_ready):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    hub.nodes[NODE] = replace(hub.nodes[NODE], owner="AB" * 32)
    result = await hub.commander.send(SOLAR, "ver")
    assert not result.sent and "on another command key" in result.reason and not fake.forwards


@pytest.mark.parametrize(("command", "says"), [("ota update", "no Wi-Fi or MQTT"), ("set mqtt1.preset x", "no Wi-Fi or MQTT"), ("set name " + "x" * 49, "no Wi-Fi, and over the mesh a command is at most 57 bytes"), ("erase", ""), ("advert now", "")])
async def test_what_a_node_would_not_take_over_the_mesh_is_not_sent(
    hass, config_entry, mqtt_client, file_upload_ready, command, says
):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    result = await hub.commander.send(SOLAR, command)
    assert (result.outcome, result.sent) == ("refused", False) and says in result.reason and not fake.forwards
    assert (await hub.commander.send(SOLAR, "set name " + "x" * 48)).ok  # 57 bytes


async def test_a_second_node_behind_a_waiting_relay_is_refused_and_not_put_in_line(
    hass, config_entry, mqtt_client, file_upload_ready
):
    """A relay has one command waiting at a time. In line, the last of many would go out long after its press."""
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    async with hub.commander._locks.setdefault(f"relay {NODE}", asyncio.Lock()):
        result = await hub.commander.send(SOLAR, "ver")
    assert (result.outcome, result.sent) == ("refused", False) and "another node's answer" in result.reason
    assert not fake.forwards
    assert (await hub.commander.send(SOLAR, "ver")).ok


async def test_not_connected_clock_unset_or_not_taken_by_the_broker(hass, config_entry, mqtt_client, file_upload_ready):
    hub, fake = await _bench(hass, config_entry, mqtt_client)
    relayed = (hub.nodes[NODE], relay.ROUTE_DIRECT)
    with patch.object(control.relay, "pick", return_value=relayed), patch.object(control.time, "time", return_value=1000.0):
        result = await hub.commander.send(SOLAR, "ver")
    assert "clock" in result.reason and not result.sent
    with patch.object(hub, "hand_over", return_value=False):
        result = await hub.commander.send(SOLAR, "ver")
    assert (result.outcome, result.sent) == ("refused", False) and "could not be sent" in result.reason
    hub.connected = False
    result = await hub.commander.send(SOLAR, "ver")
    assert "not connected" in result.reason and not fake.forwards and not hub.commander._pending


async def test_two_first_commands_at_once_keep_both_counters(hass, config_entry, mqtt_client, file_upload_ready):
    """After a start the counters are read from storage once. Two commands that both wait for that reading
    must not undo each other's count: the node refuses a counter it has seen."""
    hub, _fake = await _bench(hass, config_entry, mqtt_client)
    now = time.time()
    ahead = int(now) + 5000  # a stored counter ahead of the clock: there the clock does not hide a lost count
    commander = control.Commander(hass, hub, config_entry.entry_id)

    async def slowly():
        await asyncio.sleep(0.01)
        return {NODE: ahead, SOLAR: ahead}

    with patch.object(commander._store, "async_load", side_effect=slowly):
        first = await asyncio.gather(commander.next_counter(NODE, now), commander.next_counter(SOLAR, now))
        then = [await commander.next_counter(key, now) for key in (NODE, SOLAR)]
    assert first == [ahead + 1, ahead + 1]
    assert then == [ahead + 2, ahead + 2]
