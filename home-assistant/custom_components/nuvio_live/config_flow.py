"""Config and options flow for Nuvio Live."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_HUB_URL, CONF_TOKEN, DEFAULT_HUB, DOMAIN, LINK_PREFIX
from .hub import HubAuthError, HubClient, HubError


class NuvioLiveConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            url = user_input[CONF_HUB_URL].strip().rstrip("/")
            client = HubClient(async_get_clientsession(self.hass), url, user_input[CONF_TOKEN].strip())
            try:
                await client.devices()
            except HubAuthError:
                errors["base"] = "invalid_auth"
            except HubError:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(url)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="Nuvio Live",
                    data={CONF_HUB_URL: url, CONF_TOKEN: user_input[CONF_TOKEN].strip()},
                )
        schema = vol.Schema(
            {
                vol.Required(CONF_HUB_URL, default=DEFAULT_HUB): str,
                vol.Required(CONF_TOKEN): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            client = HubClient(async_get_clientsession(self.hass), entry.data[CONF_HUB_URL], user_input[CONF_TOKEN])
            try:
                await client.devices()
            except HubAuthError:
                errors["base"] = "invalid_auth"
            except HubError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry, data={**entry.data, CONF_TOKEN: user_input[CONF_TOKEN].strip()}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return NuvioLiveOptionsFlow()


class NuvioLiveOptionsFlow(OptionsFlow):
    """Link each TV to its Android TV Remote media player (used to wake the TV and open the app)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        coordinator = self.config_entry.runtime_data
        devices = coordinator.data or {}
        # The form shows field keys as labels, so key each field by the TV's name.
        labels: dict[str, str] = {}
        for dev_id, dev in sorted(devices.items(), key=lambda kv: kv[1].get("name", "")):
            label = f"{dev.get('name') or 'TV'}"
            if label in labels:
                label = f"{label} ({dev_id[-4:]})"
            labels[label] = dev_id
        if user_input is not None:
            return self.async_create_entry(
                data={LINK_PREFIX + labels[k]: v for k, v in user_input.items() if v and k in labels}
            )
        if not labels:
            return self.async_abort(reason="no_tvs")
        fields: dict[Any, Any] = {}
        for label, dev_id in labels.items():
            current = self.config_entry.options.get(LINK_PREFIX + dev_id)
            fields[vol.Optional(label, description={"suggested_value": current})] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain="media_player")
            )
        return self.async_show_form(step_id="init", data_schema=vol.Schema(fields))
