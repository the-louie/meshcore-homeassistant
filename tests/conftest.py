"""Fixtures: Home Assistant with this integration enabled, and a stand-in MQTT client so no
test touches the network."""

from __future__ import annotations

import socket
from unittest.mock import MagicMock, patch

import pytest

from custom_components.meshcore_homeassistant.const import CONF_PUBLIC_KEY, CONF_SEED, DOMAIN
from custom_components.meshcore_homeassistant.lou import keys

OWNER_SEED = "1112131415161718191A1B1C1D1E1F202122232425262728292A2B2C2D2E2F30"  # the spec's test owner
OWNER = keys.public_key_hex(OWNER_SEED)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any attempt to open a socket fails the test."""

    def refuse(*_a, **_k):
        raise AssertionError("a test tried to use the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture
def mqtt_client():
    """The stand-in paho client the hub gets; it records what is done to it."""
    client = MagicMock(name="paho client")
    with patch("custom_components.meshcore_homeassistant.hub._paho_client", return_value=client):
        yield client


@pytest.fixture
def file_upload_ready(hass):
    """file_upload needs the HTTP server; the integration only needs it present."""
    hass.config.components.add("file_upload")


@pytest.fixture
def config_entry(hass):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=f"lou nodes of {OWNER[:8]}",
        unique_id=OWNER,
        data={CONF_SEED: OWNER_SEED.lower(), CONF_PUBLIC_KEY: OWNER},
    )
    entry.add_to_hass(hass)
    return entry
