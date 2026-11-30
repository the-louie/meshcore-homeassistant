"""The command table and the result codes, read from mccontrol-spec's `data/commands.json`
and `data/results.json` (in `spec/`), and the parsing of the replies the integration reads.

From mccontrol-cli `mccontrol/commands.py` (is_read), `mccontrol/envelope.py` (code_name,
RESULT_HELP) and `mccontrol/nodestats.py` (parse).
"""

from __future__ import annotations

import json
from pathlib import Path

SPEC = Path(__file__).parent / "spec"
TABLE: tuple[dict, ...] = tuple(json.loads((SPEC / "commands.json").read_text(encoding="utf-8"))["table"])
RESULTS = json.loads((SPEC / "results.json").read_text(encoding="utf-8"))

# What the integration sends from its buttons and its switch. Each is in the spec's table and
# travels the deny list (tests/test_denylist.py).
REBOOT = "reboot"
READ_BATTERY = "get sensors"
STATS = "get stats"
NEIGHBOURS = "neighbors"
ADVERT = "advert"
RELAY = "get relay"
RELAY_MODES = ("off", "own", "any")


def set_relay(mode: str) -> str:
    if mode not in RELAY_MODES:
        raise ValueError(mode)
    return f"set relay {mode}"


def parse_relay_mode(reply: str | None) -> str | None:
    """`get relay`: `> off`, or `> own, forwarded ...` / `> any, ...`; the mode or None."""
    head = (reply or "").strip().lstrip(">").strip().split(",")[0].strip().lower()
    return head if head in RELAY_MODES else None


def is_error(reply: str | None) -> bool:
    """A console answer that ran but refused the value: `Err - ...`."""
    return (reply or "").strip().lstrip(">").strip().lower().startswith("err")

OK = 0


def in_table(command: str) -> bool:
    """Is the command one the table offers: as typed, or a `choice` entry with one of its choices?"""
    text = " ".join((command or "").split())
    for entry in TABLE:
        if entry["kind"] == "none" and text == entry["text"]:
            return True
        if entry["kind"] in ("choice", "multi") and any(text == f"{entry['text']} {c}".strip() for c in entry["choices"]):
            return True
    return False


def is_read(command: str) -> bool:
    """Any `get`, and the reads the table lists."""
    head = " ".join((command or "").split()).lower()
    if head.startswith("get "):
        return True
    return any(entry["read"] and entry["text"] == head for entry in TABLE)


def code_name(code: int) -> str:
    return RESULTS["codes"].get(str(code)) or RESULTS["unknown"].format(code=code)


def code_help(code: int) -> str:
    return RESULTS["help"].get(str(code), "")


# -- replies ---------------------------------------------------------------------------------

STATS_FIELDS = {
    "batt": "battery_mv",
    "up": "uptime_secs",
    "noise": "noise_floor",
    "tx": "tx_air_secs",
    "rx": "rx_air_secs",
    "sent": "packets_sent",
    "recv": "packets_received",
    "err": "errors",
    "rxerr": "recv_errors",
    "q": "queue_len",
}


def parse_pairs(reply: str | None, names: dict[str, str] | None = None) -> dict[str, int]:
    """`{name: int}` from a `> k=v k=v` reply (`get stats`, `get sensors`); unknown or
    non-integer pairs are left out. With `names`, only those keys, renamed."""
    text = (reply or "").strip().lstrip(">").strip()
    out: dict[str, int] = {}
    for pair in text.split():
        key, sep, value = pair.partition("=")
        if not sep:
            continue
        name = names.get(key) if names is not None else key
        if not name:
            continue
        try:
            out[name] = int(value.rstrip("mVs"))
        except ValueError:
            continue
    return out


def parse_stats(reply: str | None) -> dict[str, int]:
    return parse_pairs(reply, STATS_FIELDS)


def parse_battery_mv(reply: str | None) -> int | None:
    """The `batt=<mV>` of a `get sensors` (or `get stats`) reply, or None."""
    return parse_pairs(reply, {"batt": "battery_mv"}).get("battery_mv")


def parse_neighbours(reply: str | None) -> list[dict]:
    """`neighbors`: one `<8 hex>:<secs ago>:<snr x4>` per line, newest first, or `-none-`. The
    firmware cuts the list at about 134 characters, so a long list is its newest part."""
    out = []
    for line in (reply or "").replace("\r", "").split("\n"):
        parts = line.strip().split(":")
        if len(parts) != 3:
            continue
        node, ago, snr = parts
        if len(node) != 8 or any(c not in "0123456789ABCDEFabcdef" for c in node):
            continue
        try:
            out.append({"node": node.upper(), "secs_ago": int(ago), "snr": int(snr) / 4})
        except ValueError:
            continue
    return out
