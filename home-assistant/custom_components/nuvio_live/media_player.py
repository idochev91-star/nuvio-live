"""One media player per TV running Nuvio Live."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components.media_player import (
    BrowseMedia,
    MediaClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import APP_PACKAGE, CONTENT_TYPE, DOMAIN, LINK_PREFIX
from .hub import HubError

try:  # Home Assistant 2025.2+
    from homeassistant.components.media_player import SearchMedia, SearchMediaQuery

    HAS_SEARCH = hasattr(MediaPlayerEntityFeature, "SEARCH_MEDIA")
except ImportError:  # pragma: no cover - older HA
    SearchMedia = SearchMediaQuery = None  # type: ignore[assignment,misc]
    HAS_SEARCH = False

LOGGER = logging.getLogger(__name__)

CLASSES = {
    "directory": MediaClass.DIRECTORY,
    "channel": MediaClass.CHANNEL,
    "episode": MediaClass.EPISODE,
    "season": MediaClass.SEASON,
}
NAV_ITEMS = {"nav:home": "home", "nav:live_tv": "live_tv", "nav:back": "back"}


def _media_class(item: dict[str, Any]) -> MediaClass:
    if item.get("cls") in CLASSES:
        return CLASSES[item["cls"]]
    ident = item.get("id", "")
    if ident.startswith("movie:"):
        return MediaClass.MOVIE
    if ident.startswith("series:"):
        return MediaClass.TV_SHOW
    return MediaClass.VIDEO


def _to_browse(node: dict[str, Any], ident: str, extra: list[BrowseMedia] | None = None) -> BrowseMedia:
    children = list(extra or []) + [
        BrowseMedia(
            media_class=_media_class(c),
            media_content_id=c["id"],
            media_content_type=CONTENT_TYPE,
            title=c.get("title") or c["id"],
            can_play=bool(c.get("play")),
            can_expand=bool(c.get("expand")),
            thumbnail=c.get("thumb"),
        )
        for c in node.get("children", [])
    ]
    return BrowseMedia(
        media_class=MediaClass.DIRECTORY,
        media_content_id=ident,
        media_content_type=CONTENT_TYPE,
        title=node.get("title") or "Nuvio",
        can_play=False,
        can_expand=True,
        children=children,
        thumbnail=node.get("thumb"),
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def _new_tvs() -> None:
        fresh = [d for d in (coordinator.data or {}) if d not in known]
        known.update(fresh)
        if fresh:
            add(NuvioTv(coordinator, entry, dev_id) for dev_id in fresh)

    _new_tvs()
    entry.async_on_unload(coordinator.async_add_listener(_new_tvs))


class NuvioTv(CoordinatorEntity, MediaPlayerEntity):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_media_image_remotely_accessible = False

    def __init__(self, coordinator, entry: ConfigEntry, dev_id: str) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._dev_id = dev_id
        self._attr_unique_id = f"nuvio_live_{dev_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, dev_id)},
            name=self._dev.get("name") or "TV",
            manufacturer="Nuvio Live",
            model="Nuvio Live app",
        )

    # ------------------------------------------------------------- state

    @property
    def _dev(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get(self._dev_id, {})

    @property
    def _state(self) -> dict[str, Any]:
        return self._dev.get("state") or {}

    @property
    def _link(self) -> str | None:
        return self._entry.options.get(LINK_PREFIX + self._dev_id)

    @property
    def _link_state(self):
        return self.hass.states.get(self._link) if self._link else None

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        f = MediaPlayerEntityFeature.BROWSE_MEDIA | MediaPlayerEntityFeature.PLAY_MEDIA
        if HAS_SEARCH:
            f |= MediaPlayerEntityFeature.SEARCH_MEDIA
        if self._link:
            f |= (
                MediaPlayerEntityFeature.TURN_ON | MediaPlayerEntityFeature.TURN_OFF
                | MediaPlayerEntityFeature.PLAY | MediaPlayerEntityFeature.PAUSE
                | MediaPlayerEntityFeature.STOP | MediaPlayerEntityFeature.VOLUME_STEP
                | MediaPlayerEntityFeature.VOLUME_MUTE
            )
        return f

    @property
    def state(self) -> MediaPlayerState:
        link = self._link_state
        if link is not None and link.state == "off":
            return MediaPlayerState.OFF
        if not self._dev.get("online"):
            return MediaPlayerState.OFF if link is None else MediaPlayerState.ON
        if not self._dev.get("foreground"):
            return MediaPlayerState.ON  # TV on, another app in front
        if self._state.get("screen") == "player":
            if link is not None and link.state == "paused":
                return MediaPlayerState.PAUSED
            return MediaPlayerState.PLAYING
        if self._state.get("screen") == "finding_stream":
            return MediaPlayerState.BUFFERING
        return MediaPlayerState.IDLE

    @property
    def app_name(self) -> str | None:
        return "Nuvio Live" if self._dev.get("foreground") else None

    @property
    def media_title(self) -> str | None:
        return self._state.get("title") if self._dev.get("foreground") else None

    @property
    def media_series_title(self) -> str | None:
        return self._state.get("subtitle") if self._dev.get("foreground") else None

    @property
    def media_image_url(self) -> str | None:
        return self._state.get("image") if self._dev.get("foreground") else None

    @property
    def media_content_type(self) -> str | None:
        kind = self._state.get("kind")
        return {"live": "channel", "channel": "channel", "series": "tvshow", "movie": "movie"}.get(kind, "video")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "screen": self._state.get("screen"),
            "kind": self._state.get("kind"),
            "app_connected": bool(self._dev.get("online")),
            "linked_tv": self._link,
        }

    # ------------------------------------------------------------- browsing

    async def async_browse_media(self, media_content_type: str | None = None,
                                 media_content_id: str | None = None) -> BrowseMedia:
        ident = media_content_id or "root"
        try:
            node = await self.coordinator.client.browse(ident)
        except HubError as err:
            raise HomeAssistantError(str(err)) from err
        extra = None
        if ident == "root":
            extra = [BrowseMedia(
                media_class=MediaClass.APP, media_content_id="nav:live_tv", media_content_type=CONTENT_TYPE,
                title="Open the TV guide on this TV", can_play=True, can_expand=False,
            )]
        return _to_browse(node, ident, extra)

    if HAS_SEARCH:
        async def async_search_media(self, query: SearchMediaQuery) -> SearchMedia:  # type: ignore[valid-type]
            try:
                node = await self.coordinator.client.search(query.search_query)
            except HubError as err:
                raise HomeAssistantError(str(err)) from err
            return SearchMedia(result=_to_browse(node, "search").children or [])

    # ------------------------------------------------------------- playing

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        await self._bring_app_forward()
        try:
            if media_id in NAV_ITEMS:
                await self.coordinator.client.command(self._dev_id, NAV_ITEMS[media_id])
            else:
                await self.coordinator.client.play(self._dev_id, media_id)
        except HubError as err:
            raise HomeAssistantError(str(err)) from err
        await self.coordinator.async_request_refresh()

    async def _bring_app_forward(self) -> None:
        """Wake the TV and open Nuvio Live if it isn't already in front.

        The command is queued on the hub, and the app runs it as soon as it is on screen.
        """
        if self._dev.get("online") and self._dev.get("foreground"):
            return
        if not self._link:
            if not self._dev.get("online"):
                raise HomeAssistantError(
                    f"{self.name or 'This TV'} isn't connected. Open Nuvio Live on it, or link its "
                    "Android TV Remote entity in the Nuvio Live integration options so Home Assistant can wake it."
                )
            LOGGER.info("Nuvio Live is in the background on %s; queued, it will play when opened", self._dev_id)
            return
        link = self._link_state
        if link is None or link.state in ("off", "unavailable", "standby"):
            await self.hass.services.async_call("media_player", "turn_on", {"entity_id": self._link}, blocking=True)
            await asyncio.sleep(3)
        await self.hass.services.async_call(
            "media_player", "play_media",
            {"entity_id": self._link, "media_content_type": "app", "media_content_id": APP_PACKAGE},
            blocking=True,
        )

    # ------------------------------------------------------------- forwarded to the linked TV

    async def _forward(self, service: str, data: dict[str, Any] | None = None) -> None:
        if not self._link:
            raise HomeAssistantError("Link this TV's Android TV Remote entity in the integration options first")
        await self.hass.services.async_call(
            "media_player", service, {"entity_id": self._link, **(data or {})}, blocking=True
        )

    async def async_turn_on(self) -> None:
        await self._forward("turn_on")

    async def async_turn_off(self) -> None:
        await self._forward("turn_off")

    async def async_media_play(self) -> None:
        await self._forward("media_play")

    async def async_media_pause(self) -> None:
        await self._forward("media_pause")

    async def async_media_stop(self) -> None:
        await self._forward("media_stop")

    async def async_volume_up(self) -> None:
        await self._forward("volume_up")

    async def async_volume_down(self) -> None:
        await self._forward("volume_down")

    async def async_mute_volume(self, mute: bool) -> None:
        await self._forward("volume_mute", {"is_volume_muted": mute})
