"""Nuvio Live: control the Nuvio Live app on every TV from Home Assistant."""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import CONF_HUB_URL, CONF_TOKEN, DOMAIN, SCAN_SECONDS
from .hub import HubAuthError, HubClient, HubError

LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.MEDIA_PLAYER]


class NuvioCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Polls the hub for the TVs and what each one is showing."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: HubClient) -> None:
        super().__init__(
            hass, LOGGER, name=DOMAIN, update_interval=timedelta(seconds=SCAN_SECONDS),
            config_entry=entry,
        )
        self.client = client

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        try:
            return {d["id"]: d for d in await self.client.devices()}
        except HubAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except HubError as err:
            raise UpdateFailed(str(err)) from err


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    client = HubClient(async_get_clientsession(hass), entry.data[CONF_HUB_URL], entry.data.get(CONF_TOKEN, ""))
    coordinator = NuvioCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def _reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
