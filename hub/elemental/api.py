"""HTTP client for the Elemental TV (MediaHub OTT) API.

Contract notes (client build v6.0.3):
  * Bootstrap is unauthenticated: GET {host}/v1/android/config
      -> {"status":200,"data":{"apiVersion","baseUrl","loginDomain",
                               "hockeyAppId","server_time"}}
  * Auth: POST {host}/v1/users/login
      body {"email","password","grant_type":"client_credentials","rememberme":1}
      -> {"status":..,"data":{"access_token","expires_in","token_type",
                              "scope","forced_expire"}}
  * Everything else needs: Authorization: Bearer <access_token>
  * Errors use HTTP status + body envelope
      {"status":400,"subcode":200036,"error_info":{"description":"..."}}
  * Programme/channel timestamps are Unix epoch SECONDS.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import urljoin

import aiohttp
import async_timeout

from homeassistant.exceptions import HomeAssistantError

from .const import (
    DEFAULT_TIMEOUT,
    LIVE_EDGE_SECONDS,
    TIMESHIFT_CEILING_SECONDS,
    SUBCODE_ACCESS_DENIED,
    SUBCODE_BAD_CREDENTIALS,
    USER_AGENT,
)

LOGGER = logging.getLogger(__name__)


class ElementalTvError(HomeAssistantError):
    """Base error for the Elemental TV integration."""


class ElementalTvAuthError(ElementalTvError):
    """Credentials were rejected or the session is no longer valid."""


class ElementalTvUnavailable(ElementalTvError):
    """The API could not be reached or returned an unexpected response."""


class ElementalTvApiError(ElementalTvUnavailable):
    """An API error carrying Elemental's numeric subcode.

    subcode 300000 is their generic "Unknown error" — the request was authorized
    but rejected, typically because `begin` does not match a streamable slot.
    """

    def __init__(self, message: str, *, subcode: int | None = None, status: int | None = None,
                 description: str | None = None) -> None:
        """Record the subcode alongside the message."""
        super().__init__(message)
        self.subcode = subcode
        self.status = status
        self.description = description


def echoed_begin(master: str) -> int | None:
    """Read the `begin` value the server wrote back into the variant URIs."""
    match = re.search(r"[?&]begin=(\d{6,})", master)
    return int(match.group(1)) if match else None


def flatten_grouped(payload: Any) -> list[dict[str, Any]]:
    """Normalise a guide payload that may be flat, grouped, or envelope-wrapped.

    `epgs/categories/many` and `epgs/subcategories/many` answer with
    Map<categoryId, List<programme>>; `search` and the single-category routes
    answer with a flat list. Both shapes end up here.
    """
    if payload is None:
        return []
    if isinstance(payload, list):
        return [p for p in payload if isinstance(p, dict)]
    if isinstance(payload, dict):
        inner = payload.get("data")
        if inner is not None and inner is not payload:
            return flatten_grouped(inner)
        out: list[dict[str, Any]] = []
        for value in payload.values():
            out.extend(flatten_grouped(value))
        return out
    return []


def pick_variant(
    variants: list[dict[str, Any]], quality: str, begin: int | None = None
) -> dict[str, Any]:
    """Choose a variant by quality preference and return it with metadata."""
    if not variants:
        raise ElementalTvUnavailable("Playlist had no #EXT-X-STREAM-INF variants")
    ordered = sorted(variants, key=lambda v: v["bandwidth"] or 0, reverse=True)
    chosen = ordered[-1] if quality == "worst" else ordered[0]
    return {"variants": variants, "begin": begin, **chosen}


class ElementalTvApiClient:
    """Small, dependency-free async client for the Elemental TV REST API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        email: str,
        password: str,
        prefix: str = "/v1",
    ) -> None:
        """Initialise the client."""
        self._session = session
        self._host = host.rstrip("/")
        self._prefix = prefix
        self._email = email
        self._password = password
        self._token: str | None = None
        self._token_expiry: float = 0.0
        # Offset between local clock and API clock, in seconds.
        self.clock_skew: float = 0.0

    @property
    def host(self) -> str:
        """Return the resolved API base URL."""
        return self._host

    @property
    def token(self) -> str | None:
        """Return the current bearer token, if any."""
        return self._token

    def url(self, path: str) -> str:
        """Build an absolute URL for an API path."""
        return f"{self._host}{self._prefix}/{path.lstrip('/')}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_retry: bool = True,
        raw: bool = False,
    ) -> Any:
        """Perform a request; unwrap the JSON envelope unless raw is set."""
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if auth:
            # Sessions last a week and the API issues no refresh token, so re-login
            # just before expiry instead of waiting for a 200004 rejection.
            if self._token and self._token_expiry and time.time() > self._token_expiry - 300:
                self._token = None
            if not self._token:
                await self.async_login()
            headers["Authorization"] = f"Bearer {self._token}"

        try:
            async with async_timeout.timeout(DEFAULT_TIMEOUT):
                resp = await self._session.request(
                    method,
                    self.url(path),
                    headers=headers,
                    params=params,
                    json=json_body,
                )
                body_text = await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ElementalTvUnavailable(f"Cannot reach {self._host}: {err}") from err

        if raw:
            if resp.status in (401, 403) and allow_retry:
                self._token = None
                await self.async_login()
                return await self._request(
                    method, path, auth=auth, params=params,
                    json_body=json_body, allow_retry=False, raw=True,
                )
            if resp.status >= 400:
                code = None
                desc = None
                try:
                    import json as _json

                    err = _json.loads(body_text)
                    code = err.get("subcode")
                    desc = (err.get("error_info") or {}).get("description")
                except ValueError:
                    pass
                raise ElementalTvApiError(
                    f"{path} failed: HTTP {resp.status}"
                    + (f" subcode={code}" if code is not None else "")
                    + (f" {desc}" if desc else ""),
                    subcode=code,
                    status=resp.status,
                    description=desc,
                )
            return body_text

        try:
            payload = _loads(body_text)
        except ValueError as err:
            raise ElementalTvUnavailable(
                f"Non-JSON response from {path} (HTTP {resp.status})"
            ) from err

        status = payload.get("status")
        subcode = payload.get("subcode")
        description = (payload.get("error_info") or {}).get("description")

        if resp.status in (401, 403) or subcode == SUBCODE_ACCESS_DENIED:
            if auth and allow_retry:
                # Token expired/revoked: re-login once, then replay.
                self._token = None
                await self.async_login()
                return await self._request(
                    method,
                    path,
                    auth=auth,
                    params=params,
                    json_body=json_body,
                    allow_retry=False,
                )
            raise ElementalTvAuthError(description or "Access denied")

        if resp.status >= 400 or (status is not None and int(status) >= 400):
            if subcode == SUBCODE_BAD_CREDENTIALS:
                raise ElementalTvAuthError(description or "Invalid username or password")
            raise ElementalTvApiError(
                f"{path} failed: HTTP {resp.status} subcode={subcode} {description or ''}".strip(),
                subcode=subcode,
                status=resp.status,
                description=description,
            )

        data = payload.get("data", payload)
        if isinstance(data, dict) and "server_time" in data:
            try:
                self.clock_skew = float(data["server_time"]) - time.time()
            except (TypeError, ValueError):
                pass
        return data

    async def async_fetch_config(self) -> dict[str, Any]:
        """Fetch the unauthenticated bootstrap config for this build."""
        return await self._request("GET", "android/config", auth=False)

    async def async_login(self) -> dict[str, Any]:
        """Authenticate and cache the bearer token."""
        data = await self._request(
            "POST",
            "users/login",
            auth=False,
            json_body={
                "email": self._email,
                "password": self._password,
                "grant_type": "client_credentials",
                "rememberme": 1,
            },
        )
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise ElementalTvAuthError("Login succeeded but no access_token was returned")
        self._token = token
        try:
            self._token_expiry = time.time() + float(data.get("expires_in") or 0)
        except (TypeError, ValueError):
            self._token_expiry = 0.0
        LOGGER.debug("Elemental TV login ok, token valid until %s", self._token_expiry)
        return data

    # ------------------------------------------------------------------ reads

    async def async_channels(self) -> dict[str, Any]:
        """Return channels keyed by id, each embedding its current programme."""
        data = await self._request("GET", "channels")
        return data if isinstance(data, dict) else {}

    async def async_channel_categories(self) -> Any:
        """Return the channel category list."""
        return await self._request("GET", "channels/categories")

    async def async_guide_categories(self) -> Any:
        """Return guide categories (`epgs/categories`)."""
        return await self._request("GET", "epgs/categories")

    async def async_guide_for_categories(self, body: dict[str, Any]) -> Any:
        """Return programmes for many categories (`epgs/categories/many`, POST)."""
        return await self._request("POST", "epgs/categories/many", json_body=body)

    async def async_guide_changes(self, when: int) -> Any:
        """Return the incremental guide delta since an epoch-seconds timestamp."""
        return await self._request("GET", "epgs/changes", params={"when": when})

    async def async_search(self, query: str) -> list[dict[str, Any]]:
        """Search the catalogue and return programme dicts."""
        data = await self._request("GET", "search", params={"query": query})
        return data if isinstance(data, list) else []

    # ---------------------------------------------------------------- playback

    async def async_master_playlist(
        self,
        channel_id: str,
        begin: int | None = None,
        end: int | None = None,
    ) -> str:
        """Fetch the master m3u8 for a channel.

        Measured behaviour: `begin` ALONE is clamped to (now - 12h), but `begin` + `end`
        is honoured for arbitrary history, returning a window of at most 720 minutes
        starting at `begin`. Passing `end` is therefore what unlocks previous days.
        """
        when = int(begin if begin is not None else time.time() + self.clock_skew)
        params: dict[str, int] = {"begin": when}
        if end:
            params["end"] = int(end)
        text = await self._request(
            "GET",
            f"playlists/{channel_id}/playlist.m3u8",
            params=params,
            raw=True,
        )
        if not isinstance(text, str) or "#EXTM3U" not in text:
            raise ElementalTvUnavailable(f"No playlist returned for {channel_id}")
        return text

    def stream_variants(self, channel_id: str, master: str) -> list[dict[str, Any]]:
        """Turn a master playlist into absolute, header-free variant URLs."""
        base = self.url(f"playlists/{channel_id}/playlist.m3u8")
        lines = master.splitlines()
        out: list[dict[str, Any]] = []
        for idx, line in enumerate(lines):
            if not line.startswith("#EXT-X-STREAM-INF"):
                continue
            attrs = _parse_attributes(line.split(":", 1)[1]) if ":" in line else {}
            target = next(
                (n.strip() for n in lines[idx + 1 : idx + 3] if n.strip() and not n.startswith("#")),
                None,
            )
            if not target:
                continue
            out.append(
                {
                    "url": urljoin(base, target),
                    "bandwidth": _as_num(attrs.get("BANDWIDTH")),
                    "resolution": attrs.get("RESOLUTION"),
                    "name": (attrs.get("NAME") or "").strip('"'),
                    "codecs": (attrs.get("CODECS") or "").strip('"'),
                }
            )
        return out

    async def async_stream_url(
        self,
        channel_id: str,
        begin: int | None = None,
        quality: str = "best",
        alt_begins: list[int] | None = None,
        end: int | None = None,
    ) -> dict[str, Any]:
        """Resolve a playable HLS URL for a channel.

        Anchors are tried in order. A caller-supplied `begin` is paired with `end`
        (defaulting to now) because bounded requests are honoured deep into the past,
        while a bare `begin` gets clamped to the last 12 hours.
        """
        now = int(time.time() + self.clock_skew)
        candidates: list[tuple[int, int | None]] = []

        def add(value: int | None, stop: int | None) -> None:
            if value and int(value) > 0 and (int(value), stop) not in candidates:
                candidates.append((int(value), stop))

        if begin:
            # Bounded request: reaches archive content, capped server-side at 720min.
            add(begin, int(end) if end else now)
            # Fall back to a bare begin in case the channel rejects `end`.
            add(begin, None)
        for alt in alt_begins or []:
            add(alt, None)
        add(now - LIVE_EDGE_SECONDS, None)

        last_err: Exception | None = None
        for attempt, attempt_end in candidates:
            try:
                master = await self.async_master_playlist(channel_id, attempt, attempt_end)
            except ElementalTvApiError as err:
                last_err = err
                LOGGER.debug(
                    "playlist begin=%s end=%s rejected for %s: %s",
                    attempt, attempt_end, channel_id, err,
                )
                continue

            served = echoed_begin(master)
            # Only a bare-begin request can be silently clamped; bounded requests are
            # honoured exactly, so drift there means something else went wrong.
            if (
                attempt_end is None
                and served
                and abs(served - attempt) > 120
            ):
                last_err = ElementalTvApiError(
                    f"Elemental clamped begin from {attempt} to {served}; the requested "
                    "point is outside the unbounded catch-up window.",
                    subcode=None,
                    status=None,
                    description="begin clamped",
                )
                LOGGER.debug("%s", last_err)
                continue

            variants = self.stream_variants(channel_id, master)
            if not variants:
                last_err = ElementalTvApiError(
                    f"Playlist for {channel_id} had no variants at begin={attempt}",
                    subcode=None,
                    status=None,
                )
                continue

            chosen = pick_variant(variants, quality, begin=served or attempt)
            if await self.variant_is_playable(chosen["url"]):
                return {**chosen, "end": attempt_end}

            last_err = ElementalTvApiError(
                f"Playlist at begin={attempt} resolved but its segment list was empty "
                f"(channel {channel_id})",
                subcode=None,
                status=None,
            )
            LOGGER.debug("%s", last_err)

        assert last_err is not None
        if isinstance(last_err, ElementalTvApiError) and last_err.subcode == 300002:
            raise ElementalTvApiError(
                "Elemental refused the requested start time: it is outside this "
                "channel's retained window (subcode 300002).",
                subcode=last_err.subcode,
                status=last_err.status,
                description=last_err.description,
            ) from last_err
        raise last_err

    async def variant_is_playable(self, url: str) -> bool:
        """Confirm a variant playlist actually lists segments.

        Elemental returns HTTP 200 with a syntactically valid but empty playlist when
        the requested anchor has nothing to serve, so status codes alone are not enough.
        """
        try:
            async with async_timeout.timeout(DEFAULT_TIMEOUT):
                async with self._session.get(url) as resp:
                    if resp.status != 200:
                        return False
                    body = await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ElementalTvUnavailable(f"Cannot fetch variant playlist: {err}") from err
        return "#EXTINF" in body or "#EXT-X-ENDLIST" in body

    async def async_user(self) -> dict[str, Any]:
        """Return the account record (preferences, trial/subscription info)."""
        data = await self._request("GET", "users/me", params={"billing": 0})
        return data if isinstance(data, dict) else {}

    async def async_subscription_check(self) -> Any:
        """Return subscription state (`users/check`)."""
        return await self._request("GET", "users/check")

    async def async_channel_settings(self) -> Any:
        """Return per-channel visibility/lock/timeshift settings."""
        return await self._request("GET", "users/me/channelSettings")

    async def async_last_content(self) -> Any:
        """Return the resume/last-watched record."""
        return await self._request("GET", "users/me/lastContent")

    async def async_messages(self) -> list[dict[str, Any]]:
        """Return account messages."""
        data = await self._request("GET", "users/me/messages")
        if isinstance(data, dict):
            data = data.get("data") or []
        return data if isinstance(data, list) else []


_ATTR_RE = re.compile(r'([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))')


def _parse_attributes(text: str) -> dict[str, str]:
    """Parse `KEY=value,KEY2="quoted"` attribute lists from an HLS tag."""
    out: dict[str, str] = {}
    for key, quoted, plain in _ATTR_RE.findall(text):
        out[key] = quoted if quoted else (plain or "").strip()
    return out


def _as_num(value: Any) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _loads(raw: str) -> dict[str, Any]:
    """Parse a JSON body, tolerating an empty string."""
    import json

    if not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("expected a JSON object")
    return parsed
