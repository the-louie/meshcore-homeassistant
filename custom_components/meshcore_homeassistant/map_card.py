"""The Lovelace card `custom:meshcore-map-card`, bundled: its files served from the
integration's `frontend/` folder, the card's module added to every dashboard page, and the
websocket command it reads its data with (W-70).

MapLibre (frontend/maplibre-gl/, mccontrol-web's vendored copy byte for byte) is only imported by
the card when it draws a map, so the added module itself is small.
"""

from __future__ import annotations

from datetime import UTC, datetime
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .beacon_map import beacon_cache, map_model, regions_for
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

URL_BASE = f"/{DOMAIN}/frontend"
CARD_FILE = "meshcore-map-card.js"
WS_MAP = f"{DOMAIN}/map"


def _hubs(hass: HomeAssistant) -> list:
    return [
        entry.runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED and getattr(entry, "runtime_data", None) is not None
    ]


@websocket_api.websocket_command({vol.Required("type"): WS_MAP})
@websocket_api.async_response
async def ws_map(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The card's data. A region never fetched yet is fetched now (once per 15 minutes)."""
    hubs = _hubs(hass)
    regions = regions_for(hubs)
    cache = beacon_cache(hass)
    await cache.refresh(regions)
    known = [r for r in regions if r in cache.rows]
    model = map_model(hass, hubs, cache.rows_for(known))
    fetched = [cache.fetched[r] for r in known]
    connection.send_result(
        msg["id"],
        {
            **model,
            "regions": regions,
            "available": bool(known),
            "fetched": datetime.fromtimestamp(min(fetched), UTC).isoformat() if fetched else None,
        },
    )


@callback
def async_register_websocket(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_map)


async def async_register_card(hass: HomeAssistant, version: str) -> None:
    """Serve frontend/ and load the card's module on every page. Skipped where Home Assistant
    runs without its HTTP server or frontend (as in the tests)."""
    if getattr(hass, "http", None) is None:
        return
    from homeassistant.components.http import StaticPathConfig

    await hass.http.async_register_static_paths(
        [StaticPathConfig(URL_BASE, str(Path(__file__).parent / "frontend"), True)]
    )
    if "frontend" in hass.config.components:
        from homeassistant.components.frontend import add_extra_js_url

        add_extra_js_url(hass, f"{URL_BASE}/{CARD_FILE}?v={version}")
    else:
        _LOGGER.debug("the frontend is not loaded: the map card is not added")
