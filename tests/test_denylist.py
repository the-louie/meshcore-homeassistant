"""The deny list and the command table, read from the spec's data files (lou/spec, a copy of
mccontrol-spec 0f1b52d pinned by its MANIFEST.sha256). The cases are mccontrol-cli's
tests/test_denylist.py, which has a twin in the firmware's test_mqtt_control."""

from __future__ import annotations

import hashlib

import pytest

from custom_components.meshcore_homeassistant.lou import commands, denylist

SPEC = denylist.SPEC


def travels(command):
    return denylist.refusal(command) is None


def test_the_spec_files_are_the_specs_unchanged():
    lines = (SPEC / "MANIFEST.sha256").read_text().splitlines()
    pinned = dict(reversed(line.split()) for line in lines if line.strip())
    assert set(pinned) == {"denylist.json", "commands.json", "results.json", "areas.json"}
    for name, digest in pinned.items():
        assert hashlib.sha256((SPEC / name).read_bytes()).hexdigest() == digest, name
    assert {p.name for p in SPEC.iterdir() if p.is_file()} == set(pinned) | {"MANIFEST.sha256", "SOURCE"}
    assert (SPEC / "SOURCE").read_text().startswith("sweden-mesh/mccontrol-spec 52033ac")


def test_the_tuning_writes_and_every_harmless_read_travel():
    for c in ("set txdelay 0.5", "set rxdelay 0", "set af 9", "set cad on", "set int.thresh 1",
              "set flood.max 8", "set flood.max.unscoped 2", "set autoreply.delay 60",
              "get radio", "get radio.rxgain", "get af.anything", "get name", "get public.key",
              "get mqtt1.server", "get cmd", "region", "region put se-jkp *",
              "trigger test", "trigger private " + "AB" * 32, "ver", "reboot", "clkreboot",
              "neighbors", "neighbor.remove 4AC61A7F", "board", "memory", "clear stats",
              "ota check", "clock", "clock sync", "gps on", "powersaving off", "sensor get gps",
              "set name Foo", "set mqtt1.preset meshat.se", "set mqtt2.server x", "set mqtt2.password y",
              "set mqtt.presets 2", "set mqtt.iata GOT", "set mqtt.interval 10"):
        assert travels(c), c


@pytest.mark.parametrize(
    ("command", "word"),
    {
        "set prv.key 00": "identity", "set public.key 00": "identity",
        "set cmd off": "control plane", "set cmd.slot 2": "control plane",
        "set cmd.pubkey 00": "control plane", "get cmd.pubkey": "command key",
        "set wifi.pwd x": "credential", "get wifi.ssid": "network", "password x": "credential",
        "get guest.password": "credential", "set alert.psk 00": "credential",
        "get bridge.secret": "credential", "get snmp.community": "credential",
        "get mqtt.owner": "ownership", "set owner.info x": "ownership", "get tls.x": "TLS",
        "get prv.key": "private key", "get prv.keyx": "secret", "set passwordx y": "secret",
        "get mqtt1.password": "slot", "get mqtt6.token": "slot", "get mqtt3.username x": "slot",
        "erase": "destructive", "start webconfig": "SoftAP", "start ota ap": "SoftAP",
        "poweroff": "no way back", "shutdown": "no way back",
        "set bootloader.ver 2": "destructive",
        "set lat 57.78": "position", "get lon": "position", "set role repeater": "role",
        "set repeat off": "kill switch", "set repeat on": "kill switch",
        "set freq 869.6": "radio", "set radio.rxgain 1": "radio", "set tx 20": "radio",
        "set extra.sf 1": "radio", "set dutycycle 10": "radio", "tempradio 869 62.5 8 8": "radio",
        "alert test": "transmission",
        "set advert.interval 1": "airtime", "set flood.advert.interval 1": "airtime",
        "time 123": "clock", "time 1735689599": "clock", "time 17956000000": "clock", "log": "serial", "stats-core": "serial", "stats-radio-diag": "serial",
        "SET PRV.KEY 00": "identity", "  set   wifi.pwd   x ": "credential",
    }.items(),
)
def test_each_denied_group_is_refused_with_a_reason(command, word):
    why = denylist.refusal(command)
    assert why and word in why, (command, why)


def test_advert_travels_exactly_from_lou21():
    assert travels("advert") and travels("advert.zerohop") and travels(" Advert ")
    assert not travels("advert now") and not travels("advert.flood")
    assert commands.in_table(commands.ADVERT)


def test_the_boundary_rule_and_the_verbs():
    assert travels("set txdelay 1") and not travels("set tx 1")
    assert travels("set latency 1") and not travels("set lat.x 1")
    assert not travels("reboot now") and not travels("ota check x") and not travels("ota")
    assert not travels("clear") and travels("clear stats")
    assert not travels("floodscan") and not travels("setx autoreply on") and not travels("regionx put se")
    assert denylist.refusal("set") == "names no setting" and denylist.refusal("get") == "names no setting"
    assert "|" in denylist.refusal("region def a|* b|*")
    assert denylist.refusal("") == denylist.refusal("   ") == "an empty command"


def test_what_the_buttons_and_the_select_send_is_in_the_table_and_travels():
    for command in (commands.REBOOT, commands.READ_BATTERY, commands.STATS, commands.NEIGHBOURS, commands.RELAY,
                    *(commands.set_relay(m) for m in commands.RELAY_MODES)):
        assert commands.in_table(command), command
        assert travels(command), command
    assert not commands.in_table("set relay sometimes")


def test_the_table_and_the_result_texts():
    assert commands.is_read("get stats") and commands.is_read("neighbors") and not commands.is_read("reboot")
    assert commands.code_name(0) == "ok" and commands.code_name(17) == "rate-limited"
    assert commands.code_name(99) == "unknown-99"
    assert "rate limit" in commands.code_help(17)


def test_reply_parsing():
    stats = commands.parse_stats("> batt=4261mV up=1496188s noise=-114 tx=5518s rx=25369s sent=9065 recv=44345 "
                                 "err=10 rxerr=13369 q=0")
    assert stats == {"battery_mv": 4261, "uptime_secs": 1496188, "noise_floor": -114, "tx_air_secs": 5518,
                     "rx_air_secs": 25369, "packets_sent": 9065, "packets_received": 44345, "errors": 10,
                     "recv_errors": 13369, "queue_len": 0}
    assert commands.parse_stats("> (no stats sources)") == {}
    assert commands.parse_battery_mv("> batt=3881mV mcu=21.5C temp=23.5C hum=40.5%") == 3881
    assert commands.parse_battery_mv("> mcu=21.5C") is None
    assert commands.parse_neighbours("4AC61A7F:120:-22\nfd700369:5:40") == [
        {"node": "4AC61A7F", "secs_ago": 120, "snr": -5.5}, {"node": "FD700369", "secs_ago": 5, "snr": 10.0}]
    assert commands.parse_neighbours("-none-") == []


@pytest.mark.parametrize(
    ("command", "admitted"),
    [("time 1795000000", True), ("time 1735689600", True), ("time 123", False),
     ("filter add 0680", True), ("filter", True), ("advert", True), ("set radio 869.6,62.5,8,8", False)],
)
def test_the_spec_52033ac_admissions(command, admitted):
    assert (denylist.refusal(command) is None) is admitted, (command, denylist.refusal(command))
