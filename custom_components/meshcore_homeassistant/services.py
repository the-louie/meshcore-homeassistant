"""The action `meshcore_homeassistant.send_command`: one command to one node with Wi-Fi.

The node is named by its device or by its public key (64 hex). The command is any the deny
list lets through; the response is what became of it (`control.CommandResult.as_dict`): the
node's answer, the refusal and its reason, or no answer after 20 seconds.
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

SERVICE_SEND_COMMAND = "send_command"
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


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_COMMAND,
        _send_command,
        schema=SEND_COMMAND_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
