"""Nuvio Live integration tests (hub client mocked)."""
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.nuvio_live.const import DOMAIN, LINK_PREFIX
from custom_components.nuvio_live.hub import HubAuthError

DEVICES = [
    {"id": "tv-living", "name": "Living room", "online": True, "foreground": True,
     "state": {"screen": "player", "kind": "live", "title": "Nova", "subtitle": "News", "image": "http://i/x.png"}},
    {"id": "tv-bed", "name": "Bedroom", "online": False, "foreground": False, "state": {}},
]
ROOT = {"title": "Nuvio", "children": [
    {"id": "live", "title": "Live TV", "expand": True, "cls": "directory"},
    {"id": "movie:tt1", "title": "Film", "play": True, "thumb": "http://p"},
]}
H = "custom_components.nuvio_live.hub.HubClient"


async def setup(hass: HomeAssistant, options=None):
    entry = MockConfigEntry(domain=DOMAIN, data={"hub_url": "http://hub:7020", "token": "t"},
                            options=options or {}, unique_id="http://hub:7020")
    entry.add_to_hass(hass)
    with patch(f"{H}.devices", AsyncMock(return_value=DEVICES)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_config_flow(hass: HomeAssistant):
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch(f"{H}.devices", AsyncMock(side_effect=HubAuthError("x"))):
        r2 = await hass.config_entries.flow.async_configure(r["flow_id"], {"hub_url": "http://hub:7020/", "token": "bad"})
    assert r2["errors"] == {"base": "invalid_auth"}
    with patch(f"{H}.devices", AsyncMock(return_value=[])), \
         patch("custom_components.nuvio_live.async_setup_entry", AsyncMock(return_value=True)):
        r3 = await hass.config_entries.flow.async_configure(r["flow_id"], {"hub_url": "http://hub:7020/", "token": "t"})
    assert r3["type"] == "create_entry" and r3["data"]["hub_url"] == "http://hub:7020"


async def test_entities_and_state(hass: HomeAssistant):
    await setup(hass)
    living = hass.states.get("media_player.living_room")
    bed = hass.states.get("media_player.bedroom")
    assert living.state == "playing", living
    assert living.attributes["media_title"] == "Nova"
    assert living.attributes["media_series_title"] == "News"
    assert bed.state == "off"
    feats = living.attributes["supported_features"]
    assert feats & MediaPlayerEntityFeature.BROWSE_MEDIA and feats & MediaPlayerEntityFeature.PLAY_MEDIA
    assert not feats & MediaPlayerEntityFeature.TURN_ON  # no linked TV yet


async def test_browse_and_play(hass: HomeAssistant):
    await setup(hass)
    from homeassistant.components.media_player import async_process_play_media_url  # noqa: F401
    ent = hass.data["media_player"].get_entity("media_player.living_room")
    with patch(f"{H}.browse", AsyncMock(return_value=ROOT)) as br:
        node = await ent.async_browse_media()
    br.assert_awaited_with("root")
    ids = [c.media_content_id for c in node.children]
    assert ids == ["nav:live_tv", "live", "movie:tt1"]
    assert node.children[2].can_play and not node.children[1].can_play
    with patch(f"{H}.play", AsyncMock(return_value={})) as pl, patch(f"{H}.devices", AsyncMock(return_value=DEVICES)):
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": "media_player.living_room", "media_content_type": "nuvio", "media_content_id": "live:c2"},
            blocking=True)
    pl.assert_awaited_with("tv-living", "live:c2")
    with patch(f"{H}.command", AsyncMock(return_value={})) as cm, patch(f"{H}.devices", AsyncMock(return_value=DEVICES)):
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": "media_player.living_room", "media_content_type": "nuvio", "media_content_id": "nav:live_tv"},
            blocking=True)
    cm.assert_awaited_with("tv-living", "live_tv")


async def test_offline_tv_without_link_errors(hass: HomeAssistant):
    await setup(hass)
    import pytest
    from homeassistant.exceptions import HomeAssistantError
    with patch(f"{H}.play", AsyncMock(return_value={})) as pl, pytest.raises(HomeAssistantError, match="isn't connected"):
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": "media_player.bedroom", "media_content_type": "nuvio", "media_content_id": "live:c2"},
            blocking=True)
    pl.assert_not_awaited()


async def test_linked_tv_is_woken_and_app_opened(hass: HomeAssistant):
    hass.states.async_set("media_player.bedroom_tv", "off")
    await setup(hass, options={LINK_PREFIX + "tv-bed": "media_player.bedroom_tv"})
    # stand-in for the Android TV Remote entity (registered after media_player loads its own services)
    hass.services.async_remove("media_player", "turn_on")
    hass.services.async_remove("media_player", "volume_up")
    turn_on = async_mock_service(hass, "media_player", "turn_on")
    vol = async_mock_service(hass, "media_player", "volume_up")
    hass.services.async_remove("media_player", "play_media")
    play = async_mock_service(hass, "media_player", "play_media")
    ent = hass.data["media_player"].get_entity("media_player.bedroom")
    bed = hass.states.get("media_player.bedroom")
    assert bed.state == "off"
    assert bed.attributes["supported_features"] & MediaPlayerEntityFeature.TURN_ON
    with patch(f"{H}.play", AsyncMock(return_value={})) as pl, patch(f"{H}.devices", AsyncMock(return_value=DEVICES)), \
         patch("custom_components.nuvio_live.media_player.asyncio.sleep", AsyncMock()):
        await ent.async_play_media("nuvio", "ep:tt1:1:2")
    assert turn_on[0].data["entity_id"] in ("media_player.bedroom_tv", ["media_player.bedroom_tv"])
    assert play[0].data["media_content_type"] == "app" and play[0].data["media_content_id"] == "com.nuvio.tv.live"
    pl.assert_awaited_with("tv-bed", "ep:tt1:1:2")
    await ent.async_volume_up()
    assert vol[0].data["entity_id"] in ("media_player.bedroom_tv", ["media_player.bedroom_tv"])


async def test_options_flow_links_by_name(hass: HomeAssistant):
    entry = await setup(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    keys = [str(k) for k in r["data_schema"].schema]
    assert sorted(keys) == ["Bedroom", "Living room"]
    with patch(f"{H}.devices", AsyncMock(return_value=DEVICES)):
        r2 = await hass.config_entries.options.async_configure(r["flow_id"], {"Bedroom": "media_player.bedroom_tv"})
        await hass.async_block_till_done()
    assert r2["data"] == {LINK_PREFIX + "tv-bed": "media_player.bedroom_tv"}


async def test_search(hass: HomeAssistant):
    await setup(hass)
    ent = hass.data["media_player"].get_entity("media_player.living_room")
    from custom_components.nuvio_live import media_player as mp
    if not mp.HAS_SEARCH:
        return
    q = mp.SearchMediaQuery(search_query="nova")
    with patch(f"{H}.search", AsyncMock(return_value={"title": "S", "children": [
            {"id": "live:c2", "title": "Nova (live)", "play": True, "cls": "channel"}]})):
        res = await ent.async_search_media(q)
    assert [r.media_content_id for r in res.result] == ["live:c2"]
