"""Small async client for the Nuvio Live hub on the NAS."""
from __future__ import annotations

from typing import Any

import aiohttp

from homeassistant.exceptions import HomeAssistantError


class HubError(HomeAssistantError):
    """The hub could not be reached or refused the request."""


class HubAuthError(HubError):
    """Wrong hub token."""


class HubClient:
    def __init__(self, session: aiohttp.ClientSession, url: str, token: str) -> None:
        self._session = session
        self.url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        try:
            async with self._session.request(
                method, self.url + path, headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=20), **kw,
            ) as resp:
                if resp.status == 401:
                    raise HubAuthError("The hub rejected the token")
                text = await resp.text()
                if resp.status >= 400:
                    raise HubError(f"Hub said {resp.status}: {text[:200]}")
                return await resp.json(content_type=None) if text else {}
        except aiohttp.ClientError as err:
            raise HubError(f"Can't reach the hub at {self.url}: {err}") from err
        except TimeoutError as err:
            raise HubError(f"The hub at {self.url} timed out") from err

    async def devices(self) -> list[dict[str, Any]]:
        data = await self._req("GET", "/api/devices")
        return data.get("devices", [])

    async def browse(self, node: str) -> dict[str, Any]:
        return await self._req("GET", "/api/browse", params={"node": node})

    async def search(self, query: str) -> dict[str, Any]:
        return await self._req("GET", "/api/search", params={"q": query})

    async def play(self, device_id: str, item: str) -> dict[str, Any]:
        return await self._req("POST", f"/api/devices/{device_id}/play", json={"item": item})

    async def command(self, device_id: str, kind: str) -> dict[str, Any]:
        return await self._req("POST", f"/api/devices/{device_id}/command", json={"type": kind})
