"""The control plane's deny list, read from mccontrol-spec's `data/denylist.json` (in `spec/`).

The rule is mccontrol-cli's `denylist.refusal`, which mirrors the firmware's
`mqttCtrlCommandDenied` and the admitted verbs: empty, then '|', then the families (boundary:
end, a space or a dot after the prefix, any case) unless it is a whole clock step at or after
the spec's floor, then the bare prefixes of the secrets, then
a broker slot's credential read, then a bare set/get, then the verbs; anything else is not
admitted. The firmware is the authority: a node refuses what it refuses whatever this says.
The integration checks this before it seals anything, so a denied command is never sent.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

SPEC = Path(__file__).parent / "spec"
DATA = json.loads((SPEC / "denylist.json").read_text(encoding="utf-8"))

FAMILIES: tuple[tuple[str, str], ...] = tuple((f["prefix"], f["why"]) for f in DATA["families"])
PREFIXES: tuple[str, ...] = tuple(DATA["prefixes"])
SLOT_CREDENTIAL_LEAVES: tuple[str, ...] = tuple(DATA["slot_credential_leaves"])
VERBS: tuple[tuple[str, bool], ...] = tuple((v["text"], v["exact"]) for v in DATA["verbs"])
MESSAGES: dict[str, str] = DATA["messages"]
CLOCK_STEP = re.compile(DATA["mesh"]["clock_step_pattern"])
CLOCK_STEP_FLOOR: int = DATA["mesh"]["clock_step_floor"]


def clock_step(text: str) -> bool:
    """A whole `time <epoch>`, ten digits, at or after the floor: from lou-21 it travels on both
    roads (`mqttCtrlMeshClockStep`); an earlier time stays denied with the clock family."""
    return CLOCK_STEP.fullmatch(text) is not None and CLOCK_STEP_FLOOR <= int(text[5:]) <= 0xFFFFFFFF


def _boundary(text: str, prefix: str) -> bool:
    if not text.lower().startswith(prefix.lower()):
        return False
    return len(text) == len(prefix) or text[len(prefix)] in " ."


def _slot_credential_read(text: str) -> bool:
    low = text.lower()
    if not low.startswith("get mqtt") or len(low) < 10 or not low[8].isdigit():
        return False
    rest = low[9:]
    return any(
        rest.startswith(leaf) and (len(rest) == len(leaf) or rest[len(leaf)] in " .")
        for leaf in SLOT_CREDENTIAL_LEAVES
    )


def refusal(command: str | None) -> str | None:
    """Why the firmware will refuse `command` over the control plane, or None when it travels.
    The reason is for the person; the node says only `not-allowed`."""
    text = " ".join((command or "").split())
    if not text:
        return MESSAGES["empty"]
    if "|" in text:
        return MESSAGES["separator"]
    low = text.lower()
    if clock_step(text):
        return None
    for prefix, why in FAMILIES:
        if _boundary(text, prefix):
            return MESSAGES["family"].format(why=why)
    for prefix in PREFIXES:
        if low.startswith(prefix):
            return MESSAGES["secret"]
    if _slot_credential_read(text):
        return MESSAGES["slot_credential"]
    if low in ("set", "get"):
        return MESSAGES["no_setting"]
    for verb, exact in VERBS:
        if (low == verb) if exact else _boundary(text, verb):
            return None
    return MESSAGES["not_admitted"]


def needs_uplink(command: str) -> bool:
    """Whether the command is about Wi-Fi or MQTT, which a node without Wi-Fi answers `not-allowed`."""
    low = " ".join(command.split()).lower()
    return low in DATA["mesh"]["needs_uplink"] or re.match(re.escape(DATA["mesh"]["needs_uplink_slot_prefix"]) + r"[0-9]\.", low) is not None
