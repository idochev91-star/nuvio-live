"""End-to-end test of hub.py against mock_upstream (run: python3 -I tests/test_hub.py)."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, ".."), HERE]

TMP = tempfile.mkdtemp()
os.environ.update(
    ELEMENTAL_EMAIL="me@example.com", ELEMENTAL_PASSWORD="pw", DATA_DIR=TMP, HUB_TOKEN="secret",
    RADARR_API_KEY="k", SONARR_API_KEY="k",
)

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

import mock_upstream  # noqa: E402


async def main() -> None:
    mock = web.AppRunner(mock_upstream.app())
    await mock.setup()
    await web.TCPSite(mock, "127.0.0.1", 18080).start()
    base = "http://127.0.0.1:18080"
    os.environ.update(RADARR_URL=base, SONARR_URL=base, CINEMETA_URL=base)

    import hub  # noqa: E402  (reads env at import)

    hub.DEFAULT_HOST = base
    session = aiohttp.ClientSession()
    app = hub.build_app(session)
    h = app["hub"]
    await h.el.refresh()
    assert h.el.last_error is None, h.el.last_error
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 17020).start()
    H = "http://127.0.0.1:17020"
    auth = {"Authorization": "Bearer secret"}

    async with aiohttp.ClientSession() as c:
        st = await (await c.get(f"{H}/api/status")).json()
        print("status:", st["channels"], "channels,", st["guide"]["programmes"], "programmes,",
              st["guide_days_back"], "days back, sources", st["sources_last_run"])
        assert st["channels"] == 3 and st["guide_days_back"] >= 6.9

        ch = await (await c.get(f"{H}/api/channels")).json()
        names = [x["name"] for x in ch["channels"]]
        logos = [x["logo"] for x in ch["channels"]]
        assert names == ["BNT 1", "Nova", "bTV"], names
        assert all(logos), logos
        assert all(x["now"] for x in ch["channels"][:2]), ch["channels"]

        now = ch["now"]
        g = await (await c.get(f"{H}/api/guide", params={"from": now - 7200, "to": now + 7200})).json()
        assert set(g["programmes"]) == {"c1", "c2", "c3"}, g["programmes"].keys()
        g2 = await (await c.get(f"{H}/api/guide", params={"from": now - 7200, "to": now, "channels": "c2"})).json()
        assert set(g2["programmes"]) == {"c2"}

        # overlap cleanup: c1 currentepg (now-1800, 1h) vs category rows on the hour - no dup starts inside
        rows = g["programmes"]["c1"]
        for a, b in zip(rows, rows[1:]):
            assert a[1] <= b[0] + 1 or a[0] == b[0], (a, b)

        # favourites
        r = await c.post(f"{H}/api/favourites/toggle/c2")
        assert (await r.json())["favourites"] == ["c2"]
        r = await c.put(f"{H}/api/favourites", json={"favourites": ["c3", "c1"]})
        assert (await r.json())["favourites"] == ["c3", "c1"]

        # playback
        live = await c.get(f"{H}/play/live/c1.m3u8")
        txt = await live.text()
        assert live.status == 200 and txt.startswith("#EXTM3U") and "BANDWIDTH=5000000" in txt, txt
        assert f"{base}/v1/playlists/c1/t.abc/hi.m3u8" in txt, txt
        arc = await c.get(f"{H}/play/archive/c3/{now - 3 * 86400}/{now - 3 * 86400 + 3600}.m3u8")
        atxt = await arc.text()
        assert arc.status == 200 and f"begin={now - 3 * 86400}" in atxt, atxt
        old = await c.get(f"{H}/play/archive/c3/{now - 30 * 86400}/{now - 30 * 86400 + 60}.m3u8")
        assert old.status == 404
        bad = await c.get(f"{H}/play/live/nope.m3u8")
        assert bad.status == 502, bad.status

        # HA routes need the token
        assert (await c.get(f"{H}/api/devices")).status == 401

        # a TV polls; HA sends a play; the TV receives it
        poll = asyncio.create_task(c.get(f"{H}/tv/poll", params={"id": "tv1", "name": "Living room", "fg": "1", "timeout": "5"}))
        await asyncio.sleep(0.3)
        devs = await (await c.get(f"{H}/api/devices", headers=auth)).json()
        assert devs["devices"][0]["name"] == "Living room" and devs["devices"][0]["online"]
        t0 = time.time()
        pr = await c.post(f"{H}/api/devices/tv1/play", json={"item": "live:c2"}, headers=auth)
        assert pr.status == 200, await pr.text()
        got = await (await poll).json()
        assert time.time() - t0 < 1.5, "long-poll did not wake"
        assert got["commands"][0]["type"] == "live" and got["commands"][0]["channel"] == "c2", got

        # latest play wins while TV is away
        await c.post(f"{H}/api/devices/tv1/play", json={"item": "movie:tt4154796"}, headers=auth)
        await c.post(f"{H}/api/devices/tv1/play", json={"item": "ep:tt6226232:1:2"}, headers=auth)
        await c.post(f"{H}/api/devices/tv1/command", json={"type": "home"}, headers=auth)
        got = await (await c.get(f"{H}/tv/poll", params={"id": "tv1", "timeout": "1"})).json()
        types = [x["type"] for x in got["commands"]]
        assert types == ["stream", "home"], types
        ep = got["commands"][0]
        assert ep["videoId"] == "tt6226232:1:2" and ep["episodeTitle"] == "Two", ep

        # state report
        await c.post(f"{H}/tv/state", json={"id": "tv1", "screen": "player", "kind": "live", "title": "Nova"})
        devs = await (await c.get(f"{H}/api/devices", headers=auth)).json()
        assert devs["devices"][0]["state"]["title"] == "Nova"

        # browse tree
        async def browse(node):
            r = await c.get(f"{H}/api/browse", params={"node": node}, headers=auth)
            assert r.status == 200, (node, r.status, await r.text())
            return await r.json()

        root = await browse("root")
        assert [x["id"] for x in root["children"]][:1] == ["live"]
        fav = await browse("live/fav")
        assert [x["id"] for x in fav["children"]] == ["chan/c3", "chan/c1"], fav
        chan = await browse("chan/c3")
        assert chan["children"][0]["id"] == "live:c3" and len(chan["children"]) == 9
        day = await browse(chan["children"][4]["id"])  # 3 days ago
        assert day["children"] and all(x["id"].startswith("cu:c3:") for x in day["children"]), day
        today = await browse(chan["children"][1]["id"])
        for x in today["children"]:
            assert int(x["id"].split(":")[2]) <= now
        cu = day["children"][0]["id"]
        pr = await c.post(f"{H}/api/devices/tv1/play", json={"item": cu}, headers=auth)
        cmd = (await pr.json())["command"]
        assert cmd["type"] == "archive" and cmd["title"].startswith("c3 show"), cmd

        movies = await browse("nas/movies")
        assert [x["id"] for x in movies["children"]] == ["movie:tt4154796"], movies
        shows = await browse("nas/shows")
        assert [x["id"] for x in shows["children"]] == ["series:tt6226232"]
        seasons = await browse("series:tt6226232")
        assert [x["title"] for x in seasons["children"]] == ["Season 1", "Season 2", "Specials"], seasons
        eps = await browse("series:tt6226232/1")
        assert [x["id"] for x in eps["children"]] == ["ep:tt6226232:1:1", "ep:tt6226232:1:2"]
        pop = await browse("pop/movie/0")
        assert pop["children"][0]["id"] == "movie:tt0111161" and pop["children"][-1]["title"] == "More…"
        await browse("live/now")

        s = await (await c.get(f"{H}/api/search", params={"q": "nova"}, headers=auth)).json()
        assert s["children"][0]["id"] == "live:c2", s
        s = await (await c.get(f"{H}/api/search", params={"q": "c3 show"}, headers=auth)).json()
        assert any(x["id"].startswith("cu:c3:") for x in s["children"]), s

    await runner.cleanup()
    await session.close()
    await mock.cleanup()
    print("ALL HUB TESTS PASSED")


asyncio.run(main())
