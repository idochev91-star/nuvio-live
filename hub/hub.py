#!/usr/bin/env python3
"""Living-room hub: Elemental TV guide + playback for Nuvio, and TV remote control for HA.

One small aiohttp service on the NAS.

  For the TVs (modified Nuvio, "Live TV" tab):
    GET  /api/channels                     channels in Elemental order, favourite flag, now-playing
    GET  /api/guide?from=&to=[&channels=]   programmes in a time window (compact rows)
    GET  /api/favourites   PUT /api/favourites   POST /api/favourites/toggle/{id}
    GET  /play/live/{channel}.m3u8          fresh live master playlist
    GET  /play/archive/{channel}/{begin}/{end}.m3u8   catch-up master playlist
    GET  /tv/poll?id=&name=&fg=             long-poll for remote commands (TV -> hub)
    POST /tv/state                          what the TV is showing now

  For Home Assistant (needs the hub token):
    GET  /api/devices                       the TVs and what they're doing
    GET  /api/browse?node=                  browse tree (live TV, NAS library, popular, series)
    GET  /api/search?q=                     channels, recent programmes, films, shows
    POST /api/devices/{id}/play  {"item": "<id from browse>"}
    POST /api/devices/{id}/command {"type": "home" | "live_tv" | ...}

  GET /api/status                           health, guide coverage, last error (no secrets)

Credentials come from the environment (settings.env); nothing secret is ever returned.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

from elemental.api import (
    ElementalTvApiClient,
    ElementalTvAuthError,
    ElementalTvError,
    flatten_grouped,
)
from elemental.const import DEFAULT_HOST

LOG = logging.getLogger("hub")

# ------------------------------------------------------------------ settings


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


EMAIL = env("ELEMENTAL_EMAIL")
PASSWORD = env("ELEMENTAL_PASSWORD")
PORT = int(env("HUB_PORT", "7020"))
HUB_TOKEN = env("HUB_TOKEN")
DATA_DIR = env("DATA_DIR", "/data")
CATCHUP_DAYS = int(env("CATCHUP_DAYS", "7"))
GUIDE_REFRESH_MIN = int(env("GUIDE_REFRESH_MIN", "10"))
GUIDE_PAGE = int(env("GUIDE_PAGE", "500"))
TZ = ZoneInfo(env("TZ", "Europe/London"))
RADARR_URL = env("RADARR_URL", "http://radarr:7878").rstrip("/")
RADARR_KEY = env("RADARR_API_KEY")
SONARR_URL = env("SONARR_URL", "http://sonarr:8989").rstrip("/")
SONARR_KEY = env("SONARR_API_KEY")
CINEMETA = env("CINEMETA_URL", "https://v3-cinemeta.strem.io").rstrip("/")

ONLINE_SECONDS = 45  # a TV that hasn't polled for this long counts as offline
COMMAND_TTL = 120  # queued commands older than this are dropped
POLL_MAX = 25

# ------------------------------------------------------------------ guide store


class Store:
    """SQLite guide + favourites. Small, synchronous, one connection."""

    def __init__(self, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS channels(
              id TEXT PRIMARY KEY, name TEXT, number INTEGER, logo TEXT,
              category TEXT, active INTEGER DEFAULT 1, updated REAL);
            CREATE TABLE IF NOT EXISTS programmes(
              chan TEXT, start INTEGER, stop INTEGER, title TEXT, subtitle TEXT,
              category TEXT, image TEXT, content_id TEXT, source TEXT,
              PRIMARY KEY(chan, start));
            CREATE INDEX IF NOT EXISTS prog_time ON programmes(stop, start);
            CREATE TABLE IF NOT EXISTS favourites(id TEXT PRIMARY KEY, sort INTEGER);
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
            """
        )
        self.db.commit()

    # meta
    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def put(self, key: str, value: Any) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(value)))

    # channels
    def upsert_channels(self, rows: list[dict[str, Any]]) -> None:
        now = time.time()
        seen = [r["id"] for r in rows]
        for r in rows:
            self.db.execute(
                "INSERT INTO channels(id,name,number,logo,category,active,updated) "
                "VALUES(?,?,?,?,?,1,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
                "number=excluded.number, logo=COALESCE(excluded.logo, channels.logo), "
                "category=excluded.category, active=1, updated=excluded.updated",
                (r["id"], r["name"], r["number"], r["logo"], r["category"], now),
            )
        if seen:
            marks = ",".join("?" * len(seen))
            self.db.execute(f"UPDATE channels SET active=0 WHERE id NOT IN ({marks})", seen)
        self.db.commit()

    def channels(self) -> list[dict[str, Any]]:
        favs = self.favourites()
        rows = self.db.execute(
            "SELECT * FROM channels WHERE active=1 "
            "ORDER BY number IS NULL, number, lower(name)"
        ).fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"] or r["id"],
                "number": r["number"],
                "logo": r["logo"],
                "category": r["category"],
                "favourite": r["id"] in favs,
            }
            for r in rows
        ]

    def channel(self, chan: str) -> dict[str, Any] | None:
        return next((c for c in self.channels() if c["id"] == chan), None)

    # programmes
    def upsert_programmes(self, progs: list[dict[str, Any]], source: str) -> int:
        n = 0
        for p in progs:
            chan, start, stop = p.get("chan"), p.get("start"), p.get("stop")
            if not chan or not start or not stop or stop <= start:
                continue
            # A corrected guide moves slots; drop anything starting strictly inside this one.
            self.db.execute(
                "DELETE FROM programmes WHERE chan=? AND start>? AND start<?",
                (chan, start, stop),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO programmes VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    chan, start, stop, p.get("title"), p.get("subtitle"),
                    p.get("category"), p.get("image"), p.get("content_id"), source,
                ),
            )
            n += 1
        self.db.commit()
        return n

    def prune(self, before: int) -> None:
        self.db.execute("DELETE FROM programmes WHERE stop < ?", (before,))
        self.db.commit()

    def guide(self, t_from: int, t_to: int, chans: list[str] | None) -> dict[str, list[list[Any]]]:
        sql = (
            "SELECT chan,start,stop,title,subtitle,category,image FROM programmes "
            "WHERE stop > ? AND start < ?"
        )
        args: list[Any] = [t_from, t_to]
        if chans:
            sql += f" AND chan IN ({','.join('?' * len(chans))})"
            args += chans
        out: dict[str, list[list[Any]]] = {}
        for r in self.db.execute(sql + " ORDER BY chan, start", args):
            out.setdefault(r[0], []).append(list(r)[1:])
        return out

    def programmes_for(self, chan: str, t_from: int, t_to: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM programmes WHERE chan=? AND stop>? AND start<? ORDER BY start",
            (chan, t_from, t_to),
        ).fetchall()

    def now_playing(self, now: int) -> dict[str, sqlite3.Row]:
        rows = self.db.execute(
            "SELECT * FROM programmes WHERE start<=? AND stop>?", (now, now)
        ).fetchall()
        return {r["chan"]: r for r in rows}

    def search_programmes(self, q: str, t_from: int, t_to: int, limit: int = 40) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM programmes WHERE title LIKE ? AND start>=? AND start<? "
            "ORDER BY start DESC LIMIT ?",
            (f"%{q}%", t_from, t_to, limit),
        ).fetchall()

    def coverage(self) -> dict[str, Any]:
        r = self.db.execute(
            "SELECT COUNT(*), MIN(start), MAX(stop), COUNT(DISTINCT chan) FROM programmes"
        ).fetchone()
        by_src = dict(
            self.db.execute("SELECT source, COUNT(*) FROM programmes GROUP BY source").fetchall()
        )
        return {
            "programmes": r[0],
            "channels_with_guide": r[3],
            "earliest": r[1],
            "latest": r[2],
            "by_source": by_src,
        }

    # favourites
    def favourites(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT id FROM favourites ORDER BY sort")]

    def set_favourites(self, ids: list[str]) -> None:
        self.db.execute("DELETE FROM favourites")
        for i, cid in enumerate(dict.fromkeys(ids)):
            self.db.execute("INSERT INTO favourites VALUES(?,?)", (cid, i))
        self.db.commit()


# ------------------------------------------------------------------ parsing helpers


def _num(v: Any) -> int | None:
    try:
        return int(float(v)) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _artwork(photos: Any) -> str | None:
    """Same two payload shapes the HA integration handles."""
    if isinstance(photos, dict):
        base = photos.get("baseURL")
        if base:
            for key in ("png700White", "png350White", "png350LeftWhite"):
                if photos.get(key):
                    return f"{base.rstrip('/')}/{photos[key]}"
        return photos.get("url") or None
    if isinstance(photos, list):
        order = {"cover": 0, "wallpaper": 1, "poster": 2, "backdrop": 3}
        items = [x for x in photos if isinstance(x, dict) and x.get("url")]
        items.sort(key=lambda x: order.get(str(x.get("type") or "").lower(), 9))
        return str(items[0]["url"]) if items else None
    return photos if isinstance(photos, str) and photos else None


def _logo(raw: Any) -> str | None:
    if isinstance(raw, str):
        return raw or None
    if isinstance(raw, dict):
        for v in raw.values():
            got = _logo(v)
            if got and got.startswith("http"):
                return got
    if isinstance(raw, list):
        for v in raw:
            got = _logo(v)
            if got:
                return got
    return None


def programme_row(raw: dict[str, Any]) -> dict[str, Any]:
    cid = raw.get("contentId") or raw.get("content_id")
    return {
        "chan": str(raw.get("chanId") or raw.get("chan_id") or "") or None,
        "start": _num(raw.get("start")),
        "stop": _num(raw.get("stop")),
        "title": raw.get("title"),
        "subtitle": raw.get("subtitle") or raw.get("vendorsubtitle"),
        "category": raw.get("major_category"),
        "image": _artwork(raw.get("photos")),
        "content_id": str(cid) if cid else None,
    }


def master_playlist(stream: dict[str, Any]) -> str:
    """Rebuild a master playlist with absolute variant URLs (adaptive bitrate kept)."""
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    variants = stream.get("variants") or [stream]
    for v in sorted(variants, key=lambda x: x.get("bandwidth") or 0, reverse=True):
        attrs = [f"BANDWIDTH={int(v.get('bandwidth') or 1_000_000)}"]
        if v.get("resolution"):
            attrs.append(f"RESOLUTION={v['resolution']}")
        if v.get("codecs"):
            attrs.append(f'CODECS="{v["codecs"]}"')
        if v.get("name"):
            attrs.append(f'NAME="{v["name"]}"')
        lines.append("#EXT-X-STREAM-INF:" + ",".join(attrs))
        lines.append(v["url"])
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ Elemental side


class Elemental:
    def __init__(self, session: aiohttp.ClientSession, store: Store) -> None:
        self.session = session
        self.store = store
        self.api: ElementalTvApiClient | None = None
        self.last_error: str | None = None
        self.last_refresh: float | None = None
        self.sources: dict[str, int] = {}
        self._lock = asyncio.Lock()

    async def client(self) -> ElementalTvApiClient:
        if self.api is None:
            if not EMAIL or not PASSWORD:
                raise ElementalTvAuthError("ELEMENTAL_EMAIL / ELEMENTAL_PASSWORD are not set")
            api = ElementalTvApiClient(self.session, DEFAULT_HOST, EMAIL, PASSWORD)
            try:
                cfg = await api.async_fetch_config()
                base = cfg.get("baseUrl") if isinstance(cfg, dict) else None
                if base:
                    api = ElementalTvApiClient(self.session, base, EMAIL, PASSWORD)
            except ElementalTvError as err:
                LOG.warning("config bootstrap failed, using default host: %s", err)
            await api.async_login()
            self.api = api
        return self.api

    def now(self) -> int:
        return int(time.time() + (self.api.clock_skew if self.api else 0))

    async def refresh(self) -> None:
        async with self._lock:
            try:
                await self._refresh()
                self.last_error = None
            except Exception as err:  # noqa: BLE001 - keep the loop alive
                self.last_error = f"{type(err).__name__}: {err}"
                LOG.warning("guide refresh failed: %s", self.last_error)
                if isinstance(err, ElementalTvAuthError):
                    self.api = None

    async def _refresh(self) -> None:
        api = await self.client()
        now = self.now()
        counts: dict[str, int] = {}

        raw = await api.async_channels()
        chans, current = [], []
        for key, c in (raw or {}).items():
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or key)
            chans.append(
                {
                    "id": cid,
                    "name": c.get("name") or cid,
                    "number": _num(c.get("position")),
                    "logo": _logo(c.get("thumbnail")) or _logo(c.get("logos")),
                    "category": str(c.get("category")) if c.get("category") is not None else None,
                }
            )
            if isinstance(c.get("currentepg"), dict):
                row = programme_row(c["currentepg"])
                row["chan"] = row["chan"] or cid
                current.append(row)
        if not chans:
            raise ElementalTvError("Elemental returned no channels - is the subscription active?")
        self.store.upsert_channels(chans)
        counts["channels.currentepg"] = self.store.upsert_programmes(current, "current")

        # Category guide: paged, the richest source the integration found.
        try:
            cats = await api.async_guide_categories()
            ids = [
                int(v["id"]) for v in (cats or {}).values()
                if isinstance(v, dict) and str(v.get("id", "")).lstrip("-").isdigit()
            ] if isinstance(cats, dict) else []
            total = 0
            for page in range(4):
                body = {"categories": [{"id": i, "count": GUIDE_PAGE, "offset": page * GUIDE_PAGE} for i in ids]}
                rows = [programme_row(p) for p in flatten_grouped(await api.async_guide_for_categories(body))]
                total += self.store.upsert_programmes(rows, "categories")
                if len(rows) < GUIDE_PAGE * max(1, len(ids)) // 2:
                    break
            counts["epgs/categories/many"] = total
        except ElementalTvError as err:
            LOG.info("category guide unavailable: %s", err)

        # Change feed since our last sync (first run: the whole catch-up window).
        since = _num(self.store.get("changes_since")) or now - CATCHUP_DAYS * 86400
        try:
            rows = [programme_row(p) for p in flatten_grouped(await api.async_guide_changes(since))]
            counts["epgs/changes"] = self.store.upsert_programmes(rows, "changes")
            self.store.put("changes_since", now - 300)
        except ElementalTvError as err:
            LOG.info("guide changes unavailable: %s", err)

        self.store.prune(now - (CATCHUP_DAYS + 1) * 86400)
        self.store.db.commit()
        self.sources = counts
        self.last_refresh = time.time()
        LOG.info("guide refreshed: %s", counts)

    async def playlist(self, chan: str, begin: int | None, end: int | None) -> str:
        api = await self.client()
        try:
            stream = await api.async_stream_url(chan, begin, "best", None, end)
        except ElementalTvAuthError:
            self.api = None
            api = await self.client()
            stream = await api.async_stream_url(chan, begin, "best", None, end)
        except ElementalTvError:
            if begin is not None:
                raise
            # Live: fall back to anchoring on the current programme, as the HA integration does.
            cur = self.store.now_playing(self.now()).get(chan)
            if not cur:
                raise
            stream = await api.async_stream_url(chan, None, "best", [int(cur["start"])], None)
        return master_playlist(stream)


# ------------------------------------------------------------------ TVs (remote control)


class Devices:
    def __init__(self, path: str) -> None:
        self.path = path
        self.devices: dict[str, dict[str, Any]] = {}
        self.queues: dict[str, list[dict[str, Any]]] = {}
        self.events: dict[str, asyncio.Event] = {}
        try:
            with open(path, encoding="utf-8") as fh:
                self.devices = json.load(fh)
        except (OSError, ValueError):
            self.devices = {}

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.devices, fh, indent=1)
        os.replace(tmp, self.path)

    def touch(self, dev_id: str, name: str | None, fg: bool | None) -> dict[str, Any]:
        dev = self.devices.setdefault(dev_id, {"id": dev_id, "name": name or dev_id, "state": {}})
        changed = False
        if name and dev.get("name") != name:
            dev["name"] = name
            changed = True
        if fg is not None:
            dev["foreground"] = fg
        dev["last_seen"] = time.time()
        if changed or "saved" not in dev:
            dev["saved"] = True
            self.save()
        return dev

    def public(self, dev: dict[str, Any]) -> dict[str, Any]:
        online = time.time() - dev.get("last_seen", 0) < ONLINE_SECONDS
        return {
            "id": dev["id"],
            "name": dev.get("name") or dev["id"],
            "online": online,
            "foreground": bool(online and dev.get("foreground")),
            "state": dev.get("state") or {},
            "last_seen": dev.get("last_seen"),
        }

    def enqueue(self, dev_id: str, cmd: dict[str, Any]) -> None:
        cmd = {**cmd, "id": secrets.token_hex(6), "queued": time.time()}
        q = self.queues.setdefault(dev_id, [])
        # A new play request replaces any play still waiting (latest click wins).
        plays = ("live", "archive", "stream")
        if cmd["type"] in plays:
            q[:] = [c for c in q if c.get("type") not in plays]
        q.append(cmd)
        self.events.setdefault(dev_id, asyncio.Event()).set()

    async def wait(self, dev_id: str, timeout: float) -> list[dict[str, Any]]:
        ev = self.events.setdefault(dev_id, asyncio.Event())
        if not self._fresh(dev_id):
            ev.clear()
            try:
                await asyncio.wait_for(ev.wait(), timeout)
            except asyncio.TimeoutError:
                pass
        out = self._fresh(dev_id)
        self.queues[dev_id] = []
        ev.clear()
        return out

    def _fresh(self, dev_id: str) -> list[dict[str, Any]]:
        cutoff = time.time() - COMMAND_TTL
        q = [c for c in self.queues.get(dev_id, []) if c["queued"] > cutoff]
        self.queues[dev_id] = q
        return list(q)


# ------------------------------------------------------------------ library (for HA browsing)


class Library:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session
        self._cache: dict[str, tuple[float, Any]] = {}

    async def _get(self, url: str, headers: dict[str, str] | None = None, ttl: int = 600) -> Any:
        hit = self._cache.get(url)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        async with self.session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
        self._cache[url] = (time.time(), data)
        return data

    @staticmethod
    def _poster(images: list[dict[str, Any]] | None) -> str | None:
        for img in images or []:
            if img.get("coverType") == "poster":
                return img.get("remoteUrl") or img.get("url")
        return None

    async def nas_movies(self) -> list[dict[str, Any]]:
        if not RADARR_KEY:
            return []
        rows = await self._get(f"{RADARR_URL}/api/v3/movie", {"X-Api-Key": RADARR_KEY}, ttl=120)
        out = [
            {"id": f"movie:{m['imdbId']}", "title": f"{m['title']} ({m.get('year')})",
             "thumb": self._poster(m.get("images")), "play": True}
            for m in rows if m.get("hasFile") and m.get("imdbId")
        ]
        return sorted(out, key=lambda x: x["title"].lower())

    async def nas_shows(self) -> list[dict[str, Any]]:
        if not SONARR_KEY:
            return []
        rows = await self._get(f"{SONARR_URL}/api/v3/series", {"X-Api-Key": SONARR_KEY}, ttl=120)
        out = [
            {"id": f"series:{s['imdbId']}", "title": s["title"],
             "thumb": self._poster(s.get("images")), "expand": True}
            for s in rows
            if s.get("imdbId") and (s.get("statistics") or {}).get("episodeFileCount", 0) > 0
        ]
        return sorted(out, key=lambda x: x["title"].lower())

    async def popular(self, kind: str, skip: int = 0) -> list[dict[str, Any]]:
        extra = f"/skip={skip}" if skip else ""
        data = await self._get(f"{CINEMETA}/catalog/{kind}/top{extra}.json")
        return [self._meta_item(m, kind) for m in data.get("metas", []) if m.get("id", "").startswith("tt")]

    async def search(self, q: str) -> list[dict[str, Any]]:
        out = []
        for kind in ("movie", "series"):
            try:
                data = await self._get(f"{CINEMETA}/catalog/{kind}/top/search={quote(q)}.json")
            except aiohttp.ClientError:
                continue
            out += [self._meta_item(m, kind) for m in data.get("metas", [])[:15] if m.get("id", "").startswith("tt")]
        return out

    @staticmethod
    def _meta_item(m: dict[str, Any], kind: str) -> dict[str, Any]:
        year = m.get("releaseInfo") or m.get("year")
        title = f"{m.get('name')} ({year})" if year else str(m.get("name"))
        if kind == "movie":
            return {"id": f"movie:{m['id']}", "title": title, "thumb": m.get("poster"), "play": True}
        return {"id": f"series:{m['id']}", "title": title, "thumb": m.get("poster"), "expand": True}

    async def series_meta(self, imdb: str) -> dict[str, Any]:
        data = await self._get(f"{CINEMETA}/meta/series/{imdb}.json", ttl=3600)
        return data.get("meta") or {}

    async def movie_meta(self, imdb: str) -> dict[str, Any]:
        try:
            data = await self._get(f"{CINEMETA}/meta/movie/{imdb}.json", ttl=3600)
            return data.get("meta") or {}
        except aiohttp.ClientError:
            return {}


# ------------------------------------------------------------------ web app


def fmt_time(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M")


def day_label(d: datetime, today: datetime) -> str:
    delta = (today.date() - d.date()).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Yesterday"
    return d.strftime("%A %d %b")


class Hub:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.store = Store(os.path.join(DATA_DIR, "guide.db"))
        self.el = Elemental(session, self.store)
        self.devices = Devices(os.path.join(DATA_DIR, "devices.json"))
        self.lib = Library(session)

    # ---- auth for HA-facing routes
    @staticmethod
    def check_token(req: web.Request) -> None:
        if not HUB_TOKEN:
            return
        got = req.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if not secrets.compare_digest(got, HUB_TOKEN):
            raise web.HTTPUnauthorized(text="bad hub token")

    # ---- guide for TVs
    async def channels(self, req: web.Request) -> web.Response:
        now = self.el.now()
        playing = self.store.now_playing(now)
        out = []
        for c in self.store.channels():
            p = playing.get(c["id"])
            c["now"] = (
                {"title": p["title"], "start": p["start"], "stop": p["stop"], "image": p["image"]}
                if p else None
            )
            out.append(c)
        return web.json_response({"now": now, "catchup_days": CATCHUP_DAYS, "channels": out})

    async def guide(self, req: web.Request) -> web.Response:
        now = self.el.now()
        t_from = _num(req.query.get("from")) or now - 3600
        t_to = _num(req.query.get("to")) or now + 6 * 3600
        t_to = min(t_to, t_from + 2 * 86400)  # keep responses bounded
        chans = [c for c in req.query.get("channels", "").split(",") if c] or None
        return web.json_response(
            {
                "now": now,
                "from": t_from,
                "to": t_to,
                "fields": ["start", "stop", "title", "subtitle", "category", "image"],
                "programmes": self.store.guide(t_from, t_to, chans),
            }
        )

    async def get_favs(self, req: web.Request) -> web.Response:
        return web.json_response({"favourites": self.store.favourites()})

    async def put_favs(self, req: web.Request) -> web.Response:
        body = await req.json()
        ids = [str(x) for x in body.get("favourites", []) if x]
        self.store.set_favourites(ids)
        return web.json_response({"favourites": self.store.favourites()})

    async def toggle_fav(self, req: web.Request) -> web.Response:
        cid = req.match_info["chan"]
        favs = self.store.favourites()
        self.store.set_favourites([f for f in favs if f != cid] if cid in favs else favs + [cid])
        return web.json_response({"favourites": self.store.favourites()})

    # ---- playback
    async def play_live(self, req: web.Request) -> web.Response:
        return await self._playlist(req.match_info["chan"], None, None)

    async def play_archive(self, req: web.Request) -> web.Response:
        begin, end = _num(req.match_info["begin"]), _num(req.match_info["end"])
        if not begin or not end or end <= begin:
            raise web.HTTPBadRequest(text="begin/end must be epoch seconds, end > begin")
        if begin < self.el.now() - (CATCHUP_DAYS + 1) * 86400:
            raise web.HTTPNotFound(text="older than the catch-up window")
        return await self._playlist(req.match_info["chan"], begin, end)

    async def _playlist(self, chan: str, begin: int | None, end: int | None) -> web.Response:
        try:
            text = await self.el.playlist(chan, begin, end)
        except ElementalTvError as err:
            LOG.warning("playlist %s %s-%s failed: %s", chan, begin, end, err)
            raise web.HTTPBadGateway(text=f"Elemental refused this stream: {err}")
        return web.Response(
            text=text,
            content_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )

    # ---- TV side of the remote
    async def tv_poll(self, req: web.Request) -> web.Response:
        dev_id = req.query.get("id", "").strip()[:64]
        if not dev_id:
            raise web.HTTPBadRequest(text="id required")
        fg = req.query.get("fg")
        self.devices.touch(dev_id, req.query.get("name", "").strip()[:60] or None,
                           None if fg is None else fg == "1")
        timeout = min(float(req.query.get("timeout", POLL_MAX)), POLL_MAX)
        cmds = await self.devices.wait(dev_id, timeout)
        self.devices.touch(dev_id, None, None)
        return web.json_response({"commands": cmds})

    async def tv_state(self, req: web.Request) -> web.Response:
        body = await req.json()
        dev_id = str(body.get("id", "")).strip()[:64]
        if not dev_id:
            raise web.HTTPBadRequest(text="id required")
        dev = self.devices.touch(dev_id, (body.get("name") or "").strip()[:60] or None,
                                 bool(body.get("foreground", True)))
        keep = ("screen", "kind", "title", "subtitle", "image", "channel", "content_id")
        dev["state"] = {k: body.get(k) for k in keep if body.get(k) not in (None, "")}
        dev["state"]["since"] = time.time()
        return web.json_response({"ok": True})

    # ---- HA side
    async def list_devices(self, req: web.Request) -> web.Response:
        self.check_token(req)
        return web.json_response({"devices": [self.devices.public(d) for d in self.devices.devices.values()]})

    async def command(self, req: web.Request) -> web.Response:
        self.check_token(req)
        dev_id = req.match_info["dev"]
        if dev_id not in self.devices.devices:
            raise web.HTTPNotFound(text="unknown TV")
        body = await req.json()
        kind = body.get("type")
        if kind not in ("home", "live_tv", "back"):
            raise web.HTTPBadRequest(text="type must be home, live_tv or back (use /play for media)")
        self.devices.enqueue(dev_id, {"type": kind})
        return web.json_response(self.devices.public(self.devices.devices[dev_id]))

    async def play(self, req: web.Request) -> web.Response:
        self.check_token(req)
        dev_id = req.match_info["dev"]
        if dev_id not in self.devices.devices:
            raise web.HTTPNotFound(text="unknown TV")
        body = await req.json()
        cmd = await self.resolve_item(str(body.get("item", "")))
        self.devices.enqueue(dev_id, cmd)
        return web.json_response({**self.devices.public(self.devices.devices[dev_id]), "command": cmd})

    async def resolve_item(self, item: str) -> dict[str, Any]:
        parts = item.split(":")
        kind = parts[0]
        if kind == "live" and len(parts) == 2:
            ch = self.store.channel(parts[1]) or {"name": parts[1], "logo": None}
            return {"type": "live", "channel": parts[1], "title": ch["name"], "image": ch.get("logo")}
        if kind == "cu" and len(parts) == 4:
            chan, start, stop = parts[1], _num(parts[2]), _num(parts[3])
            row = next((r for r in self.store.programmes_for(chan, start - 1, start + 1) if r["start"] == start), None)
            ch = self.store.channel(chan) or {"name": chan}
            return {
                "type": "archive", "channel": chan, "begin": start, "end": stop,
                "title": (row["title"] if row else None) or ch["name"],
                "subtitle": f"{ch['name']} · {datetime.fromtimestamp(start, TZ):%a %d %b %H:%M}",
                "image": (row["image"] if row else None) or ch.get("logo"),
            }
        if kind == "movie" and len(parts) == 2:
            m = await self.lib.movie_meta(parts[1])
            return {"type": "stream", "contentType": "movie", "contentId": parts[1], "videoId": parts[1],
                    "title": m.get("name") or parts[1], "poster": m.get("poster"),
                    "backdrop": m.get("background"), "logo": m.get("logo"), "year": m.get("releaseInfo")}
        if kind == "ep" and len(parts) == 4:
            imdb, s, e = parts[1], int(parts[2]), int(parts[3])
            meta = await self.lib.series_meta(imdb)
            ep = next((v for v in meta.get("videos", []) if v.get("season") == s and v.get("episode") == e), {})
            return {"type": "stream", "contentType": "series", "contentId": imdb,
                    "videoId": f"{imdb}:{s}:{e}", "season": s, "episode": e,
                    "title": meta.get("name") or imdb, "episodeTitle": ep.get("name") or ep.get("title"),
                    "poster": meta.get("poster"), "backdrop": meta.get("background"), "logo": meta.get("logo")}
        raise web.HTTPBadRequest(text=f"not playable: {item}")

    async def browse(self, req: web.Request) -> web.Response:
        self.check_token(req)
        node = req.query.get("node", "root")
        try:
            return web.json_response(await self.browse_node(node))
        except aiohttp.ClientError as err:
            raise web.HTTPBadGateway(text=f"library source unavailable: {err}")

    async def browse_node(self, node: str) -> dict[str, Any]:
        now = self.el.now()
        p = node.split("/")
        if node == "root":
            return {"title": "Nuvio", "children": [
                {"id": "live", "title": "Live TV", "expand": True, "cls": "directory"},
                {"id": "nas/movies", "title": "Films on the NAS", "expand": True, "cls": "directory"},
                {"id": "nas/shows", "title": "Shows on the NAS", "expand": True, "cls": "directory"},
                {"id": "pop/movie/0", "title": "Popular films", "expand": True, "cls": "directory"},
                {"id": "pop/series/0", "title": "Popular shows", "expand": True, "cls": "directory"},
            ]}
        if node == "live":
            return {"title": "Live TV", "children": [
                {"id": "live/fav", "title": "Favourites", "expand": True, "cls": "directory"},
                {"id": "live/all", "title": "All channels", "expand": True, "cls": "directory"},
                {"id": "live/now", "title": "On now", "expand": True, "cls": "directory"},
            ]}
        if node in ("live/fav", "live/all", "live/now"):
            playing = self.store.now_playing(now)
            chans = self.store.channels()
            if node == "live/fav":
                order = self.store.favourites()
                chans = sorted([c for c in chans if c["favourite"]], key=lambda c: order.index(c["id"]))
            kids = []
            for c in chans:
                cur = playing.get(c["id"])
                label = f"{c['number']}. {c['name']}" if c["number"] is not None else c["name"]
                if node == "live/now":
                    kids.append({"id": f"live:{c['id']}", "play": True, "cls": "channel",
                                 "title": f"{c['name']} — {cur['title'] if cur else 'Live'}",
                                 "thumb": (cur["image"] if cur and cur["image"] else c["logo"])})
                else:
                    kids.append({"id": f"chan/{c['id']}", "expand": True, "cls": "channel",
                                 "title": label + (f" — {cur['title']}" if cur and cur["title"] else ""),
                                 "thumb": c["logo"]})
            return {"title": {"live/fav": "Favourites", "live/all": "All channels", "live/now": "On now"}[node],
                    "children": kids}
        if p[0] == "chan" and len(p) == 2:
            c = self.store.channel(p[1])
            if not c:
                raise web.HTTPNotFound(text="unknown channel")
            today = datetime.fromtimestamp(now, TZ)
            kids = [{"id": f"live:{c['id']}", "title": "▶ Watch live", "play": True,
                     "cls": "channel", "thumb": c["logo"]}]
            for back in range(CATCHUP_DAYS + 1):
                d = today - timedelta(days=back)
                kids.append({"id": f"chan/{c['id']}/{d:%Y-%m-%d}", "title": day_label(d, today),
                             "expand": True, "cls": "directory"})
            return {"title": c["name"], "thumb": c["logo"], "children": kids}
        if p[0] == "chan" and len(p) == 3:
            c = self.store.channel(p[1]) or {"name": p[1], "logo": None}
            day = datetime.strptime(p[2], "%Y-%m-%d").replace(tzinfo=TZ)
            lo, hi = int(day.timestamp()), int((day + timedelta(days=1)).timestamp())
            oldest = now - CATCHUP_DAYS * 86400
            kids = []
            for r in self.store.programmes_for(p[1], lo, hi):
                if r["start"] < lo or r["start"] > now or r["start"] < oldest:
                    continue
                live = r["start"] <= now < r["stop"]
                kids.append({
                    "id": f"cu:{p[1]}:{r['start']}:{min(r['stop'], now) if not live else r['stop']}",
                    "title": f"{fmt_time(r['start'])}  {r['title'] or 'Programme'}" + ("  (on now)" if live else ""),
                    "thumb": r["image"] or c["logo"], "play": True, "cls": "episode",
                })
            return {"title": f"{c['name']} · {day_label(day, datetime.fromtimestamp(now, TZ))}",
                    "children": kids}
        if node == "nas/movies":
            return {"title": "Films on the NAS", "children": await self.lib.nas_movies()}
        if node == "nas/shows":
            return {"title": "Shows on the NAS", "children": await self.lib.nas_shows()}
        if p[0] == "pop" and len(p) == 3:
            kind, skip = p[1], int(p[2])
            kids = await self.lib.popular(kind, skip)
            if kids:
                kids.append({"id": f"pop/{kind}/{skip + len(kids)}", "title": "More…", "expand": True,
                             "cls": "directory"})
            return {"title": "Popular films" if kind == "movie" else "Popular shows", "children": kids}
        if node.startswith("series:"):
            sp = node.split("/")
            imdb = sp[0].split(":", 1)[1]
            meta = await self.lib.series_meta(imdb)
            videos = [v for v in meta.get("videos", []) if isinstance(v.get("season"), int)]
            if len(sp) == 1:
                seasons = sorted({v["season"] for v in videos if v["season"] > 0}) + (
                    [0] if any(v["season"] == 0 for v in videos) else [])
                return {"title": meta.get("name") or imdb, "thumb": meta.get("poster"), "children": [
                    {"id": f"series:{imdb}/{s}", "title": f"Season {s}" if s else "Specials",
                     "expand": True, "cls": "season", "thumb": meta.get("poster")} for s in seasons]}
            season = int(sp[1])
            eps = sorted((v for v in videos if v["season"] == season), key=lambda v: v.get("episode") or 0)
            return {"title": f"{meta.get('name')} · Season {season}", "children": [
                {"id": f"ep:{imdb}:{season}:{v.get('episode')}", "play": True, "cls": "episode",
                 "title": f"{v.get('episode')}. {v.get('name') or v.get('title') or 'Episode'}",
                 "thumb": v.get("thumbnail") or meta.get("poster")} for v in eps]}
        raise web.HTTPNotFound(text=f"unknown node {node}")

    async def search(self, req: web.Request) -> web.Response:
        self.check_token(req)
        q = req.query.get("q", "").strip()
        if len(q) < 2:
            return web.json_response({"title": "Search", "children": []})
        now = self.el.now()
        ql = q.lower()
        kids = [
            {"id": f"live:{c['id']}", "title": f"{c['name']} (live)", "play": True, "cls": "channel",
             "thumb": c["logo"]}
            for c in self.store.channels() if ql in (c["name"] or "").lower()
        ]
        names = {c["id"]: c["name"] for c in self.store.channels()}
        for r in self.store.search_programmes(q, now - CATCHUP_DAYS * 86400, now):
            kids.append({"id": f"cu:{r['chan']}:{r['start']}:{min(r['stop'], now)}", "play": True, "cls": "episode",
                         "title": f"{r['title']} — {names.get(r['chan'], r['chan'])}, "
                                  f"{datetime.fromtimestamp(r['start'], TZ):%a %H:%M}",
                         "thumb": r["image"]})
        try:
            kids += await self.lib.search(q)
        except aiohttp.ClientError as err:
            LOG.info("film search unavailable: %s", err)
        return web.json_response({"title": f"Search: {q}", "children": kids})

    async def status(self, req: web.Request) -> web.Response:
        cov = self.store.coverage()
        return web.json_response({
            "elemental_logged_in": bool(self.el.api and self.el.api.token),
            "last_refresh": self.el.last_refresh,
            "last_error": self.el.last_error,
            "sources_last_run": self.el.sources,
            "channels": len(self.store.channels()),
            "guide": cov,
            "guide_days_back": round((self.el.now() - cov["earliest"]) / 86400, 1) if cov["earliest"] else 0,
            "tvs": [self.devices.public(d) for d in self.devices.devices.values()],
            "token_required": bool(HUB_TOKEN),
        })


async def refresher(hub: Hub) -> None:
    while True:
        await hub.el.refresh()
        await asyncio.sleep(GUIDE_REFRESH_MIN * 60)


def build_app(session: aiohttp.ClientSession) -> web.Application:
    hub = Hub(session)
    app = web.Application()
    app["hub"] = hub
    r = app.router
    r.add_get("/api/status", hub.status)
    r.add_get("/api/channels", hub.channels)
    r.add_get("/api/guide", hub.guide)
    r.add_get("/api/favourites", hub.get_favs)
    r.add_put("/api/favourites", hub.put_favs)
    r.add_post("/api/favourites/toggle/{chan}", hub.toggle_fav)
    r.add_get("/play/live/{chan}.m3u8", hub.play_live)
    r.add_get("/play/archive/{chan}/{begin}/{end}.m3u8", hub.play_archive)
    r.add_get("/tv/poll", hub.tv_poll)
    r.add_post("/tv/state", hub.tv_state)
    r.add_get("/api/devices", hub.list_devices)
    r.add_post("/api/devices/{dev}/play", hub.play)
    r.add_post("/api/devices/{dev}/command", hub.command)
    r.add_get("/api/browse", hub.browse)
    r.add_get("/api/search", hub.search)
    return app


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    session = aiohttp.ClientSession()
    app = build_app(session)
    task = asyncio.create_task(refresher(app["hub"]))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    LOG.info("hub listening on :%s (token %s)", PORT, "on" if HUB_TOKEN else "OFF")
    try:
        await asyncio.Event().wait()
    finally:
        task.cancel()
        await runner.cleanup()
        await session.close()


if __name__ == "__main__":
    asyncio.run(main())
