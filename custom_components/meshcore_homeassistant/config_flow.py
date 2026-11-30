"""Setup in the UI: the mccontrol key backup file and its passphrase; per node, the battery; the
map's regions; the owner's node book on or off."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    FileSelector,
    FileSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import battery
from .beacon_map import parse_regions
from .const import (
    BROKER_HOST,
    CONF_BOOK,
    CONF_CHEMISTRY,
    CONF_KEY_FILE,
    CONF_MAP_REGIONS,
    CONF_NODE,
    CONF_PASSPHRASE,
    CONF_PUBLIC_KEY,
    CONF_SEED,
    DOMAIN,
)
from .lou import keyfile, keys

MAX_KEY_FILE = 64 * 1024

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_KEY_FILE): FileSelector(FileSelectorConfig(accept=".json,.txt,.seed")),
        vol.Optional(CONF_PASSPHRASE): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
    }
)


def _read_upload(hass: HomeAssistant, file_id: str) -> str:
    with process_uploaded_file(hass, file_id) as path:
        data = Path(path).read_bytes()[: MAX_KEY_FILE + 1]
    if len(data) > MAX_KEY_FILE:
        raise keyfile.KeyFileError("not_a_key", "the file is far larger than a key file")
    return data.decode("utf-8", "replace")


class LouConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                text = await self.hass.async_add_executor_job(
                    _read_upload, self.hass, user_input[CONF_KEY_FILE]
                )
                seed = await self.hass.async_add_executor_job(
                    keyfile.read, text, user_input.get(CONF_PASSPHRASE) or ""
                )
            except keyfile.KeyFileError as exc:
                errors["base"] = exc.reason
            except ValueError:
                errors["base"] = "upload_failed"
            else:
                public = keys.public_key_hex(seed)
                await self.async_set_unique_id(public)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"lou nodes of {public[: keys.NODE_HEX_LEN]}",
                    data={CONF_SEED: seed, CONF_PUBLIC_KEY: public},
                )
        return self.async_show_form(
            step_id="user",
            data_schema=USER_SCHEMA,
            errors=errors,
            description_placeholders={"broker": BROKER_HOST},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> OptionsFlow:
        return LouOptionsFlow()


class LouOptionsFlow(OptionsFlow):
    """A node's battery chemistry, the map card's extra regions, or the node book on or off."""

    _node: str

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["battery", "map", "book"])

    async def async_step_book(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The owner's node book on the command server (W-42); off asks first, then clears it."""
        current = bool(self.config_entry.options.get(CONF_BOOK, True))
        if user_input is not None:
            if current and not user_input[CONF_BOOK]:
                return await self.async_step_book_off()
            return self.async_create_entry(data={**self.config_entry.options, CONF_BOOK: user_input[CONF_BOOK]})
        return self.async_show_form(
            step_id="book", data_schema=vol.Schema({vol.Required(CONF_BOOK, default=current): BooleanSelector()})
        )

    async def async_step_book_off(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Confirmed: an empty retained message clears the server's copy, then no more reading
        or writing. The copy kept in Home Assistant stays, for when it is switched on again."""
        errors: dict[str, str] = {}
        if user_input is not None:
            hub = getattr(self.config_entry, "runtime_data", None)
            if hub is not None and await hub.book_clear():
                return self.async_create_entry(data={**self.config_entry.options, CONF_BOOK: False})
            errors["base"] = "not_connected"
        return self.async_show_form(step_id="book_off", data_schema=vol.Schema({}), errors=errors)

    async def async_step_map(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """IATA codes the map card fetches besides those the nodes name (W-70)."""
        if user_input is not None:
            regions = parse_regions(user_input.get(CONF_MAP_REGIONS) or "")
            return self.async_create_entry(data={**self.config_entry.options, CONF_MAP_REGIONS: ", ".join(regions)})
        current = self.config_entry.options.get(CONF_MAP_REGIONS) or ""
        return self.async_show_form(
            step_id="map",
            data_schema=vol.Schema({vol.Optional(CONF_MAP_REGIONS, default=current): str}),
        )

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        hub = getattr(self.config_entry, "runtime_data", None)
        nodes = dict(sorted(((k, n.name or n.short) for k, n in (hub.nodes if hub else {}).items()), key=lambda kv: kv[1].lower()))
        if not nodes:
            return self.async_abort(reason="no_nodes")
        if user_input is not None:
            self._node = user_input[CONF_NODE]
            return await self.async_step_chemistry()
        options = [SelectOptionDict(value=k, label=f"{name} ({k[: keys.NODE_HEX_LEN]})") for k, name in nodes.items()]
        return self.async_show_form(
            step_id="battery",
            data_schema=vol.Schema(
                {vol.Required(CONF_NODE): SelectSelector(SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN))}
            ),
        )

    async def async_step_chemistry(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        chosen = dict(self.config_entry.options.get(CONF_CHEMISTRY) or {})
        if user_input is not None:
            chosen[self._node] = user_input[CONF_CHEMISTRY]
            return self.async_create_entry(data={**self.config_entry.options, CONF_CHEMISTRY: chosen})
        hub = self.config_entry.runtime_data
        node = hub.nodes.get(self._node)
        return self.async_show_form(
            step_id="chemistry",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CHEMISTRY, default=chosen.get(self._node, battery.DEFAULT)): SelectSelector(
                        SelectSelectorConfig(
                            options=list(battery.CHEMISTRIES),
                            translation_key=CONF_CHEMISTRY,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
            description_placeholders={"node": (node.name or node.short) if node else self._node[: keys.NODE_HEX_LEN]},
        )
