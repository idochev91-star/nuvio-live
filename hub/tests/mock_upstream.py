"""Fake Elemental + Radarr/Sonarr + Cinemeta, enough to drive hub.py end to end."""
from __future__ import annotations

import time

from aiohttp import web

NOW = int(time.time())
CHANS = {
    "c1": {"id": "c1", "name": "BNT 1", "position": 1, "thumbnail": {"png": "http://img/bnt.png"}},
    "c2": {"id": "c2", "name": "Nova", "position": 2, "thumbnail": "http://img/nova.png"},
    "c3": {"id": "c3", "name": "bTV", "position": 3, "logos": ["http://img/btv.png"]},
}


def progs(chan: str, start: int, n: int, length: int = 3600) -> list[dict]:
    return [
        {"chanId": chan, "start": start + i * length, "stop": start + (i + 1) * length,
         "title": f"{chan} show {i}", "contentId": f"{chan}-{i}",
         "photos": {"baseURL": "http://img/epg", "png700White": f"{chan}{i}.png"}}
        for i in range(n)
    ]


def envelope(data):
    return web.json_response({"status": 200, "data": data})


async def config(req):
    return envelope({"baseUrl": str(req.url.origin()), "server_time": NOW})


async def login(req):
    body = await req.json()
    if body.get("password") != "pw":
        return web.json_response({"status": 400, "subcode": 200036,
                                  "error_info": {"description": "bad"}}, status=400)
    return envelope({"access_token": "tok", "expires_in": 604800})


def authed(req):
    if req.headers.get("Authorization") != "Bearer tok":
        raise web.HTTPUnauthorized()


async def channels(req):
    authed(req)
    out = {}
    for k, c in CHANS.items():
        cur = progs(k, NOW - 1800, 1)[0]
        out[k] = {**c, "currentepg": cur}
    return envelope(out)


async def cats(req):
    authed(req)
    return envelope({"news": {"id": 1, "name": "News"}, "films": {"id": 2, "name": "Films"}})


async def cats_many(req):
    authed(req)
    body = await req.json()
    off = body["categories"][0]["offset"]
    if off:
        return envelope({"1": [], "2": []})
    return envelope({"1": progs("c1", NOW - 6 * 3600, 12), "2": progs("c2", NOW - 3 * 3600, 6, 5400)})


async def changes(req):
    authed(req)
    when = int(req.query["when"])
    # pretend the change feed reaches back a week for c3
    return envelope(progs("c3", max(when, NOW - 7 * 86400), 84, 7200))


async def playlist(req):
    ch = req.match_info["ch"]
    if ch not in CHANS:
        return web.json_response({"status": 400, "subcode": 100001}, status=400)
    begin = req.query.get("begin")
    return web.Response(text=(
        "#EXTM3U\n"
        f'#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"\n'
        f"t.abc/hi.m3u8?begin={begin}\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=960x540\n"
        f"t.abc/lo.m3u8?begin={begin}\n"
    ))


async def variant(req):
    return web.Response(text="#EXTM3U\n#EXTINF:6,\nseg1.ts\n")


async def radarr(req):
    return web.json_response([
        {"title": "Avengers: Endgame", "year": 2019, "imdbId": "tt4154796", "hasFile": True,
         "images": [{"coverType": "poster", "remoteUrl": "http://img/endgame.jpg"}]},
        {"title": "Not here", "year": 2020, "imdbId": "tt1", "hasFile": False},
    ])


async def sonarr(req):
    return web.json_response([
        {"title": "Young Sheldon", "imdbId": "tt6226232", "statistics": {"episodeFileCount": 10}, "images": []},
        {"title": "Empty", "imdbId": "tt2", "statistics": {"episodeFileCount": 0}},
    ])


async def cine_catalog(req):
    kind = req.match_info["kind"]
    return web.json_response({"metas": [
        {"id": "tt0111161" if kind == "movie" else "tt0903747", "name": "Top one", "releaseInfo": "1994",
         "poster": "http://img/p.jpg"}]})


async def cine_meta(req):
    kind, imdb = req.match_info["kind"], req.match_info["id"]
    if kind == "movie":
        return web.json_response({"meta": {"id": imdb, "name": "A Film", "poster": "http://img/f.jpg"}})
    return web.json_response({"meta": {"id": imdb, "name": "A Show", "poster": "http://img/s.jpg", "videos": [
        {"season": 1, "episode": 1, "name": "Pilot"}, {"season": 1, "episode": 2, "name": "Two"},
        {"season": 2, "episode": 1, "name": "Back"}, {"season": 0, "episode": 1, "name": "Special"}]}})


def app() -> web.Application:
    a = web.Application()
    r = a.router
    r.add_get("/v1/android/config", config)
    r.add_post("/v1/users/login", login)
    r.add_get("/v1/channels", channels)
    r.add_get("/v1/epgs/categories", cats)
    r.add_post("/v1/epgs/categories/many", cats_many)
    r.add_get("/v1/epgs/changes", changes)
    r.add_get("/v1/playlists/{ch}/playlist.m3u8", playlist)
    r.add_get("/v1/playlists/{ch}/t.abc/{v}", variant)
    r.add_get("/api/v3/movie", radarr)
    r.add_get("/api/v3/series", sonarr)
    r.add_get("/catalog/{kind}/top.json", cine_catalog)
    r.add_get("/catalog/{kind}/top/{extra}.json", cine_catalog)
    r.add_get("/meta/{kind}/{id}.json", cine_meta)
    return a
