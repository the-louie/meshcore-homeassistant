"""Setup in the UI: the key file and its passphrase; the options flow's battery per node."""

from __future__ import annotations

from contextlib import contextmanager
import json
import pathlib
from unittest.mock import patch

import pytest

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType

from custom_components.meshcore_homeassistant.const import CONF_CHEMISTRY, CONF_PUBLIC_KEY, CONF_SEED, DOMAIN

from .test_hub import ALIVE, ANNOUNCE, NODE, SOLAR, SOLAR_SEED
from .conftest import OWNER_SEED
from .sealing import alive_payload, announce_entry

FILE_ID = "4b0c7c5e-6d2a-4f3e-9a51-0f6f2a1c9e11"
KB = json.loads((pathlib.Path(__file__).parent / "vectors" / "key-backup-vectors.json").read_text(encoding="utf-8"))


@pytest.fixture
def upload(tmp_path):
    """process_uploaded_file, reading what the test put in the file."""
    path = tmp_path / "upload"

    @contextmanager
    def fake(_hass, file_id):
        assert file_id == FILE_ID
        yield path

    with patch("custom_components.meshcore_homeassistant.config_flow.process_uploaded_file", fake):
        yield path


async def _submit(hass, user_input):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    with patch("custom_components.meshcore_homeassistant.async_setup_entry", return_value=True):
        return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


async def test_backup_file_and_passphrase_make_an_entry(hass, upload):
    upload.write_text(json.dumps(KB["sealed"]))
    result = await _submit(hass, {"key_file": FILE_ID, "passphrase": KB["passphrase"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_SEED: KB["seed"], CONF_PUBLIC_KEY: KB["sealed"]["public_key"]}
    assert result["result"].unique_id == KB["sealed"]["public_key"]
    assert result["title"] == "lou nodes of " + KB["sealed"]["public_key"][:8]


async def test_wrong_passphrase(hass, upload):
    upload.write_text(json.dumps(KB["sealed"]))
    result = await _submit(hass, {"key_file": FILE_ID, "passphrase": "fel"})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "wrong_passphrase"}
    result = await _submit(hass, {"key_file": FILE_ID})
    assert result["errors"] == {"base": "wrong_passphrase"}


async def test_a_hex_file_needs_no_passphrase(hass, upload):
    upload.write_text(KB["seed"].upper() + "\n")
    result = await _submit(hass, {"key_file": FILE_ID})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["data"][CONF_SEED] == KB["seed"]


@pytest.mark.parametrize("content", [b"hello", b"\xff\xfe\x00", b"{" + b" " * 70000 + b"}"])
async def test_not_a_key(hass, upload, content):
    upload.write_bytes(content)
    result = await _submit(hass, {"key_file": FILE_ID, "passphrase": "x"})
    assert result["errors"] == {"base": "not_a_key"}


async def test_upload_lost(hass):
    @contextmanager
    def gone(_hass, _file_id):
        raise ValueError("File does not exist")
        yield  # pragma: no cover

    with patch("custom_components.meshcore_homeassistant.config_flow.process_uploaded_file", gone):
        result = await _submit(hass, {"key_file": FILE_ID})
    assert result["errors"] == {"base": "upload_failed"}


async def test_the_same_key_twice_is_refused(hass, upload):
    upload.write_text(KB["seed"])
    assert (await _submit(hass, {"key_file": FILE_ID}))["type"] is FlowResultType.CREATE_ENTRY
    result = await _submit(hass, {"key_file": FILE_ID})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_the_form_says_where_the_key_goes(hass):
    strings = json.loads(
        (pathlib.Path(__file__).parents[1] / "custom_components" / DOMAIN / "translations" / "en.json").read_text()
    )
    text = strings["config"]["step"]["user"]["description"]
    assert "backup" in text and "command your nodes" in text


# -- options ---------------------------------------------------------------------------------


async def _with_nodes(hass, config_entry, mqtt_client, file_upload_ready):
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    hub = config_entry.runtime_data
    hub.apply(hub.read(f"mcc/alive/{NODE}", alive_payload(OWNER_SEED, NODE, ALIVE).encode(), True))
    hub.apply(hub.read(f"mcc/node/{SOLAR}", announce_entry(OWNER_SEED, SOLAR_SEED, ANNOUNCE).encode(), True))
    await hass.async_block_till_done()
    return hub


async def _battery(hass, config_entry):
    """Open the options and choose the battery from the menu."""
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["battery", "map", "book"]
    return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "battery"})


async def test_options_set_one_nodes_chemistry(hass, config_entry, mqtt_client, file_upload_ready):
    await _with_nodes(hass, config_entry, mqtt_client, file_upload_ready)
    result = await _battery(hass, config_entry)
    assert result["step_id"] == "battery"
    choices = result["data_schema"].schema["node"].config["options"]
    assert {c["value"] for c in choices} == {NODE, SOLAR}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"node": SOLAR})
    assert result["step_id"] == "chemistry"
    assert result["description_placeholders"] == {"node": "SE-JKP-Solar"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_CHEMISTRY: "lifepo4"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert config_entry.options == {CONF_CHEMISTRY: {SOLAR: "lifepo4"}}


async def test_options_with_no_node_found_yet(hass, config_entry, mqtt_client, file_upload_ready):
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    result = await _battery(hass, config_entry)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "no_nodes"


async def test_options_reject_an_unknown_chemistry(hass, config_entry, mqtt_client, file_upload_ready):
    await _with_nodes(hass, config_entry, mqtt_client, file_upload_ready)
    result = await _battery(hass, config_entry)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"node": NODE})
    from homeassistant.data_entry_flow import InvalidData

    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(result["flow_id"], {CONF_CHEMISTRY: "lead-acid"})


async def test_options_map_regions_are_kept_as_iata_codes(hass, config_entry, mqtt_client, file_upload_ready):
    hass.config_entries.async_update_entry(config_entry, options={CONF_CHEMISTRY: {SOLAR: "lifepo4"}})
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "map"})
    assert result["step_id"] == "map"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"map_regions": "lpi, jkg;x  GOT"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert config_entry.options == {CONF_CHEMISTRY: {SOLAR: "lifepo4"}, "map_regions": "GOT, JKG, LPI"}
