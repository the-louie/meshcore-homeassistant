"""The action `meshcore_homeassistant.send_command`: one command to one node with Wi-Fi.

The node is named by its device or by its public key (64 hex). The command is any the deny
list lets through; the response is what became of it (`control.CommandResult.as_dict`): the
node's answer, the refusal and its reason, or no answer after 20 seconds.

`meshcore_homeassistant.add_node` adds a node to the owner's node book by its key, with a name:
it then shows as a device (unavailable until a message from it opens), here and in mccontrol,
also when it was removed before.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN
from .lou import keys
from .rekey import RekeyError, replace_key

SERVICE_SEND_COMMAND = "send_command"
SERVICE_REPLACE_KEY = "replace_key"
SERVICE_ADD_NODE = "add_node"
ATTR_NAME = "name"
ATTR_PASSPHRASE = "passphrase"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_DEVICE_ID = "device_id"
ATTR_NODE = "node"
ATTR_COMMAND = "command"

SEND_COMMAND_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional(ATTR_DEVICE_ID): cv.string,
            vol.Optional(ATTR_NODE): cv.string,
            vol.Required(ATTR_COMMAND): cv.string,
        }
    ),
    cv.has_at_least_one_key(ATTR_DEVICE_ID, ATTR_NODE),
)


ADD_NODE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_NODE): cv.string,
        vol.Optional(ATTR_NAME): vol.All(cv.string, vol.Length(max=40)),
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)


REPLACE_KEY_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_PASSPHRASE): vol.All(cv.string, vol.Length(min=1)),
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)


def _node_key(hass: HomeAssistant, call: ServiceCall) -> str:
    if call.data.get(ATTR_DEVICE_ID):
        device = dr.async_get(hass).async_get(call.data[ATTR_DEVICE_ID])
        key = next((i[1] for i in (device.identifiers if device else ()) if i[0] == DOMAIN), None)
        if key is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="not_a_node", translation_placeholders={"node": call.data[ATTR_DEVICE_ID]}
            )
        return key
    key = keys.node_key(call.data[ATTR_NODE])
    if key is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="bad_node_key", translation_placeholders={"node": call.data[ATTR_NODE]}
        )
    return key


async def _send_command(call: ServiceCall) -> ServiceResponse:
    hass = call.hass
    key = _node_key(hass, call)
    hub = next(
        (e.runtime_data for e in hass.config_entries.async_loaded_entries(DOMAIN) if key in e.runtime_data.nodes),
        None,
    )
    if hub is None or hub.commander is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="not_a_node", translation_placeholders={"node": key[:8]}
        )
    result = await hub.commander.send(key, call.data[ATTR_COMMAND])
    response: dict[str, Any] = result.as_dict()
    return response


def _one_entry(call: ServiceCall):
    entries = call.hass.config_entries.async_loaded_entries(DOMAIN)
    wanted = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if wanted:
        entries = [e for e in entries if e.entry_id == wanted]
    if len(entries) != 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="which_entry")
    return entries[0]


async def _add_node(call: ServiceCall) -> None:
    key = keys.node_key(call.data[ATTR_NODE])
    if key is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="bad_node_key", translation_placeholders={"node": call.data[ATTR_NODE]}
        )
    _one_entry(call).runtime_data.book_add(key, (call.data.get(ATTR_NAME) or "").strip() or None)


async def _replace_key(call: ServiceCall) -> ServiceResponse:
    hass = call.hass
    entry = _one_entry(call)
    try:
        return await replace_key(hass, entry, call.data[ATTR_PASSPHRASE])
    except RekeyError as exc:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="replace_key_refused", translation_placeholders={"why": str(exc)}
        ) from None


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_COMMAND,
        _send_command,
        schema=SEND_COMMAND_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REPLACE_KEY,
        _replace_key,
        schema=REPLACE_KEY_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, SERVICE_ADD_NODE, _add_node, schema=ADD_NODE_SCHEMA)
