"""The map card's data: where the owner's nodes stand, the area's other repeaters and the
neighbour links, from our Beacon (W-70).

The integration fetches `/nodes?iatas=<IATA>&neighbors=true&limit=1000` from
beacon.meshcoresverige.se, the query mccontrol-web's map makes, at most once per region every 15
minutes, and the card reads the result through the websocket command `meshcore_homeassistant/map`.
The browser never talks to Beacon. A failed fetch is logged at debug level and the card says the
positions are not available; the last good answer is kept until a new one arrives.

The regions come from the owner's nodes: a node with Wi-Fi names its region (scope) in its alive
message, which the spec's area table (lou/spec/areas.json) turns into IATA codes; a node without
Wi-Fi takes the region of the owner's node that caught its announce. The option `map_regions`
adds IATA codes by hand. A marker's state follows mccontrol's rules (lib/jobs/overview.js,
ui/tiles/data.js nodeStatus) with mccontrol's default thresholds.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_MAP_REGIONS, DOMAIN, SOURCE_ANNOUNCE
from .control import NO_ANSWER, REFUSED

if TYPE_CHECKING:
    from .control import CommandResult
    from .hub import LouHub, NodeState

_LOGGER = logging.getLogger(__name__)

BEACON_BASE = "https://beacon.meshcoresverige.se/api/v1"  # mccontrol-web lib/stats/beacon-source.json
REFRESH = timedelta(minutes=15)
TIMEOUT = 20  # seconds for one fetch
LOW_BATTERY_MV = 3500  # mccontrol's settings-store defaults: 3.5 V
NOT_HEARD = timedelta(hours=24)  # and 24 h
ANNOUNCE_SILENT = timedelta(hours=48)  # lib/jobs/overview.js ANNOUNCE_SILENT_HOURS

OK, WARN, ALERT, UNKNOWN = "ok", "warn", "alert", "unknown"

_IATA = re.compile(r"^[A-Za-z]{3}$")
_AREAS: dict[str, list[str]] | None = None


def _areas() -> dict[str, list[str]]:
    global _AREAS  # noqa: PLW0603 -- read once, the file never changes while running
    if _AREAS is None:
        data = json.loads((Path(__file__).parent / "lou" / "spec" / "areas.json").read_text(encoding="utf-8"))
        _AREAS = {a["scope"].lower(): [i.upper() for i in a["iatas"]] for a in data["areas"]}
    return _AREAS


def iatas_for_region(region: str | None) -> list[str]:
    """The IATA codes of a region as a node names it: a county scope (`se-jkp`), a scope under
    one (`se-jkp-mul`), or an IATA code itself. [] when it is none of them."""
    r = (region or "").strip().lower()
    if not r:
        return []
    areas = _areas()
    if r in areas:
        return list(areas[r])
    parents = [s for s in areas if r.startswith(s + "-")]
    if parents:
        return list(areas[max(parents, key=len)])
    return [r.upper()] if _IATA.match(r) else []


def parse_regions(text: str | Iterable[str] | None) -> list[str]:
    """The option's IATA codes: three letters each, separated by commas or spaces."""
    parts = re.split(r"[\s,;]+", text) if isinstance(text, str) else list(text or ())
    return sorted({p.strip().upper() for p in parts if _IATA.match(p.strip())})


def regions_for(hubs: Iterable[LouHub]) -> list[str]:
    """Every IATA the owners' nodes are in, plus each entry's `map_regions` option."""
    out: set[str] = set()
    for hub in hubs:
        nodes = dict(hub.nodes)
        for node in nodes.values():
            region = node.extra.get("region")
            if not region and node.catcher is not None and node.catcher.key in nodes:
                region = nodes[node.catcher.key].extra.get("region")
            out.update(iatas_for_region(region))
        out.update(parse_regions((getattr(hub, "options", None) or {}).get(CONF_MAP_REGIONS)))
    return sorted(out)


# -- Beacon's rows ---------------------------------------------------------------------------


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def placed(row: dict | None) -> bool:
    if not row:
        return False
    lat, lng = row.get("lat"), row.get("lng")
    return lat is not None and lng is not None and not (lat == 0 and lng == 0) and abs(lat) <= 90 and abs(lng) <= 180


def parse_rows(data: Any) -> list[dict[str, Any]]:
    """Beacon's `/nodes` answer as rows `{id, key, name, lat, lng, neighbours, companion}`;
    anything that is not a node with an id and a public key is skipped."""
    items = data.get("items") if isinstance(data, dict) else None
    rows = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not item.get("id") or not isinstance(item.get("publicKey"), str):
            continue
        rows.append(
            {
                "id": str(item["id"]),
                "key": item["publicKey"].upper(),
                "name": str(item.get("name") or ""),
                "lat": _num(item.get("lat")),
                "lng": _num(item.get("lng")),
                "neighbours": [str(n) for n in item.get("neighborIds") or [] if n],
                "companion": item.get("nodeTypeName") == "companion" or item.get("nodeType") == 1,
            }
        )
    return rows


class BeaconCache:
    """Beacon's rows per region, fetched at most once per region every 15 minutes (a failed try
    counts too), shared by every config entry."""

    def __init__(self, hass: HomeAssistant, base: str = BEACON_BASE) -> None:
        self.hass = hass
        self.base = base
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.fetched: dict[str, float] = {}  # unix secs of the last good answer
        self._tried: dict[str, float] = {}  # monotonic secs of the last try
        self._lock = asyncio.Lock()

    def due(self, region: str, now: float | None = None) -> bool:
        tried = self._tried.get(region)
        now = time.monotonic() if now is None else now
        return tried is None or now - tried >= REFRESH.total_seconds()

    async def refresh(self, regions: Iterable[str]) -> None:
        async with self._lock:
            for region in regions:
                if self.due(region):
                    self._tried[region] = time.monotonic()
                    await self._fetch(region)

    async def _fetch(self, region: str) -> None:
        url = f"{self.base}/nodes"
        params = {"iatas": region, "neighbors": "true", "limit": "1000"}
        try:
            async with asyncio.timeout(TIMEOUT):
                resp = await async_get_clientsession(self.hass).get(
                    url, params=params, headers={"Accept": "application/json"}
                )
                if resp.status != 200:
                    _LOGGER.debug("Beacon answered %s for %s", resp.status, region)
                    return
                data = await resp.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            _LOGGER.debug("Beacon could not be read for %s: %s", region, err)
            return
        self.rows[region] = parse_rows(data)
        self.fetched[region] = time.time()

    def rows_for(self, regions: Iterable[str]) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        for region in regions:
            for row in self.rows.get(region, []):
                seen.setdefault(row["id"], row)
        return list(seen.values())


def beacon_cache(hass: HomeAssistant) -> BeaconCache:
    data = hass.data.setdefault(DOMAIN, {})
    if "beacon" not in data:
        data["beacon"] = BeaconCache(hass)
    return data["beacon"]


# -- a node's state, as mccontrol draws it -----------------------------------------------------


def node_state(node: NodeState, last: CommandResult | None, now: datetime | None = None) -> str:
    """ok, warn (needs attention), alert (refused by the node) or unknown (nothing heard)."""
    now = now or datetime.now(UTC)
    warn = False
    heard = node.last_heard
    if node.source == SOURCE_ANNOUNCE:
        warn = heard is not None and now - heard > ANNOUNCE_SILENT
    elif heard is not None and now - heard > NOT_HEARD:
        warn = True
    if node.battery_mv is not None and node.battery_mv < LOW_BATTERY_MV:
        warn = True
    if last is not None:
        if last.outcome == REFUSED and last.sent and last.code not in (None, 0):
            return ALERT
        if last.outcome == NO_ANSWER and heard is not None:
            warn = True
    if warn:
        return WARN
    if heard is None and not (last is not None and last.ok):
        return UNKNOWN
    return OK


def _entity_for(hass: HomeAssistant, key: str) -> str | None:
    """One entity of the node's device, for the more-info dialog: Last heard if there is one."""
    registry = er.async_get(hass)
    for suffix in ("last_heard", "battery_voltage", "firmware", "uptime"):
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{key}_{suffix}")
        if entity_id:
            return entity_id
    return None


def map_model(hass: HomeAssistant, hubs: list[LouHub], rows: list[dict[str, Any]], now: datetime | None = None) -> dict:
    """What the card draws: `mine` [{key, name, state, lat, lng, entity_id}], `others`
    [{name, lat, lng}], `links` [[[lng, lat], [lng, lat]]]."""
    by_key = {r["key"]: r for r in rows}
    by_id = {r["id"]: r for r in rows}
    mine, mine_ids = [], set()
    for hub in hubs:
        for key, node in sorted(dict(hub.nodes).items()):
            row = by_key.get(key.upper())
            if row:
                mine_ids.add(row["id"])
            mine.append(
                {
                    "key": key,
                    "name": node.name or node.short,
                    "state": node_state(node, hub.last_command.get(key), now),
                    "lat": row["lat"] if placed(row) else None,
                    "lng": row["lng"] if placed(row) else None,
                    "entity_id": _entity_for(hass, key),
                }
            )
    others = [
        {"name": r["name"], "lat": r["lat"], "lng": r["lng"]}
        for r in rows
        if r["id"] not in mine_ids and placed(r) and not r["companion"]
    ]
    links, seen = [], set()
    for rid in sorted(mine_ids):
        a = by_id[rid]
        if not placed(a):
            continue
        for nid in a["neighbours"]:
            b = by_id.get(nid)
            pair = tuple(sorted((rid, nid)))
            if not placed(b) or pair in seen:
                continue
            seen.add(pair)
            links.append([[a["lng"], a["lat"]], [b["lng"], b["lat"]]])
    return {"mine": mine, "others": others, "links": links}
