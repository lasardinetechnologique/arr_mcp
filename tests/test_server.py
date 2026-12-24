"""Offline tests: the services are simulated by httpx.MockTransport."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from plex_stack_mcp.client import Stack
from plex_stack_mcp.config import Config, load_config
from plex_stack_mcp.server import build_server
from plex_stack_mcp.state import state

CONFIG = """
defaults:
  basic_auth: {username: proxy, password: "${PROXY_PASS}"}
  headers: {X-Custom: "1"}
instances:
  sonarr:        {url: "https://sonarr.example.test", api_key: s1}
  sonarr_anime:  {type: sonarr, url: "https://sonarr-anime.example.test", api_key: s2}
  radarr:        {url: "https://radarr.example.test", api_key: r1}
  radarr_remux:  {type: radarr, url: "https://radarr-remux.example.test/", api_key: r2, read_only: true}
  qbittorrent:   {url: "https://qbit.example.test", username: admin, password: pw}
  plex:          {url: "https://plex.example.test", token: ptok}
  prowlarr:      {url: "https://prowlarr.example.test", api_key: p1}
  seerr:         {url: "https://seerr.example.test", api_key: o1}
  wizarr:        {url: "https://wizarr.example.test", api_key: w1}
"""


class Router:
    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], Any] = {}

    def on(self, method: str, url: str, response: Any) -> None:
        self.routes[(method, url)] = response

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        key = (request.method, f"{request.url.scheme}://{request.url.host}{request.url.path}")
        resp = self.routes.get(key)
        if resp is None:
            return httpx.Response(404, text=f"no route {key}")
        if callable(resp):
            resp = resp(request)
        if isinstance(resp, httpx.Response):
            return resp
        return httpx.Response(200, json=resp)

    def find(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.calls if r.method == method and r.url.path == path]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PROXY_PASS", "secret")
    p = tmp_path / "config.yaml"
    p.write_text(CONFIG, encoding="utf-8")
    router = Router()
    stack = Stack(load_config(p), transport=httpx.MockTransport(router))
    mcp = build_server(stack)
    yield mcp, router
    state.stack = None


async def call(mcp, name: str, **args) -> Any:
    """Call the tool and return its raw Python value (before MCP serialization)."""
    res = await mcp.call_tool(name, args)
    return json.loads(res.content[0].text)


def test_config_env_and_defaults(env):
    stack = state.s()
    s = stack.clients["sonarr_anime"].cfg
    assert s.basic_auth == ("proxy", "secret")
    assert s.headers["X-Custom"] == "1"
    assert stack.clients["radarr_remux"].cfg.url == "https://radarr-remux.example.test"


def test_missing_env_var(tmp_path, monkeypatch):
    monkeypatch.delenv("PROXY_PASS", raising=False)
    p = tmp_path / "c.yaml"
    p.write_text(CONFIG, encoding="utf-8")
    with pytest.raises(ValueError, match="PROXY_PASS"):
        load_config(p)


async def test_ambiguous_instance_requires_name(env):
    mcp, router = env
    with pytest.raises(ToolError, match="Multiple sonarr instances"):
        await call(mcp, "sonarr_list_series")


async def test_auth_headers_and_proxy_basic_auth(env):
    mcp, router = env
    router.on("GET", "https://sonarr-anime.example.test/api/v3/series", [
        {"id": 1, "title": "Frieren", "statistics": {"episodeFileCount": 28, "episodeCount": 28}, "seasons": []}])
    rows = await call(mcp, "sonarr_list_series", instance="sonarr_anime")
    assert rows[0]["title"] == "Frieren" and rows[0]["episodes"] == "28/28"
    req = router.calls[-1]
    assert req.headers["X-Api-Key"] == "s2"
    assert req.headers["Authorization"].startswith("Basic ")
    assert req.headers["X-Custom"] == "1"


async def test_delete_series_preview_then_confirm(env):
    mcp, router = env
    router.on("GET", "https://sonarr.example.test/api/v3/series/7", {"id": 7, "title": "X", "seasons": []})
    router.on("DELETE", "https://sonarr.example.test/api/v3/series/7", httpx.Response(200))
    preview = await call(mcp, "sonarr_delete_series", series_id=7, instance="sonarr", delete_files=True)
    assert preview["dry_run"] is True
    assert not router.find("DELETE", "/api/v3/series/7")
    await call(mcp, "sonarr_delete_series", series_id=7, instance="sonarr", delete_files=True, confirm=True)
    [d] = router.find("DELETE", "/api/v3/series/7")
    assert d.url.params["deleteFiles"] == "true"


async def test_read_only_instance_blocks_writes(env):
    mcp, router = env
    with pytest.raises(ToolError, match="read-only"):
        await call(mcp, "radarr_search", movie_ids=[1], instance="radarr_remux")
    assert not router.calls


async def test_add_series_defaults_anime(env):
    mcp, router = env
    base = "https://sonarr-anime.example.test/api/v3"
    router.on("GET", f"{base}/series/lookup", [{"title": "Frieren", "tvdbId": 424536, "seasons": []}])
    router.on("GET", f"{base}/qualityprofile", [{"id": 4, "name": "Anime"}])
    router.on("GET", f"{base}/rootfolder", [{"id": 1, "path": "/data/anime"}])
    router.on("POST", f"{base}/series", lambda r: httpx.Response(201, json={**json.loads(r.content), "id": 9}))
    res = await call(mcp, "sonarr_add_series", tvdb_id=424536, instance="sonarr_anime")
    assert res["added"] and res["series"]["id"] == 9
    body = json.loads(router.find("POST", "/api/v3/series")[0].content)
    assert body["seriesType"] == "anime" and body["qualityProfileId"] == 4
    assert body["rootFolderPath"] == "/data/anime"
    assert body["addOptions"]["searchForMissingEpisodes"] is True


@pytest.mark.parametrize("ok", [httpx.Response(200, text="Ok."), httpx.Response(204)])
async def test_qbit_login_relogin_and_v5_fallback(env, ok):
    mcp, router = env
    base = "https://qbit.example.test/api/v2"
    logins = []
    router.on("POST", f"{base}/auth/login", lambda r: (logins.append(r), ok)[1])
    state_ = {"n": 0}

    def stop(r):
        state_["n"] += 1
        return httpx.Response(403) if state_["n"] == 1 else httpx.Response(404)

    router.on("POST", f"{base}/torrents/stop", stop)
    router.on("POST", f"{base}/torrents/pause", httpx.Response(200))
    await call(mcp, "qbit_action", action="pause", hashes=["abc", "def"])
    assert len(logins) == 2  # initial login + re-login after 403
    [p] = router.find("POST", "/api/v2/torrents/pause")
    assert b"hashes=abc%7Cdef" in p.content
    assert p.headers["Referer"] == "https://qbit.example.test"


async def test_plex_upload_poster_and_lock(env, tmp_path):
    mcp, router = env
    img = tmp_path / "poster.png"
    img.write_bytes(b"\x89PNG fake")
    base = "https://plex.example.test"
    router.on("POST", f"{base}/library/metadata/123/posters", httpx.Response(200))
    router.on("GET", f"{base}/library/metadata/123", {"MediaContainer": {"Metadata": [
        {"ratingKey": "123", "type": "show", "librarySectionID": 2, "Field": [{"name": "thumb", "locked": True}]}]}})
    router.on("PUT", f"{base}/library/sections/2/all", httpx.Response(200))
    res = await call(mcp, "plex_upload_artwork_file", rating_key="123", file_path=str(img), confirm=True)
    assert res["locked"] is True and res["lock_verified"] is True
    [up] = router.find("POST", "/library/metadata/123/posters")
    assert up.content == b"\x89PNG fake" and up.headers["Content-Type"] == "image/png"
    assert up.headers["X-Plex-Token"] == "ptok"
    [lock] = router.find("PUT", "/library/sections/2/all")
    assert dict(lock.url.params) == {"type": "2", "id": "123", "thumb.locked": "1"}


async def test_plex_artwork_from_url(env):
    mcp, router = env
    base = "https://plex.example.test"
    router.on("POST", f"{base}/library/metadata/55/arts", httpx.Response(200))
    await call(mcp, "plex_set_artwork_from_url", rating_key="55", url="https://img.test/a.jpg", confirm=True,
               kind="art", lock=False)
    [r] = router.find("POST", "/library/metadata/55/arts")
    assert r.url.params["url"] == "https://img.test/a.jpg"


async def test_seerr_approve_and_create(env):
    mcp, router = env
    base = "https://seerr.example.test/api/v1"
    router.on("POST", f"{base}/request/5/approve", {"id": 5, "status": 2, "type": "movie", "media": {"tmdbId": 1}})
    router.on("POST", f"{base}/request", lambda r: {"id": 6, "status": 1, **json.loads(r.content)})
    res = await call(mcp, "seerr_request_action", request_id=5, action="approve")
    assert res["status"] == "approved"
    await call(mcp, "seerr_create_request", media_type="tv", tmdb_id=209867, server_id=1)
    body = json.loads(router.find("POST", "/api/v1/request")[0].content)
    assert body == {"mediaType": "tv", "mediaId": 209867, "is4k": False, "seasons": "all", "serverId": 1}
    assert router.calls[0].headers["X-Api-Key"] == "o1"


async def test_wizarr_header(env):
    mcp, router = env
    router.on("GET", "https://wizarr.example.test/api/users", [{"id": 1}])
    assert await call(mcp, "wizarr_users") == [{"id": 1}]
    assert router.calls[-1].headers["X-API-Key"] == "w1"


async def test_health_reports_failures(env):
    mcp, router = env
    router.on("GET", "https://sonarr.example.test/api/v3/system/status", {"version": "4.0.10"})
    res = await call(mcp, "stack_health")
    by = {r["instance"]: r for r in res}
    assert by["sonarr"] == {"instance": "sonarr", "ok": True, "version": "4.0.10"}
    assert by["radarr"]["ok"] is False and "404" in by["radarr"]["error"]


async def test_raw_api_delete_requires_confirm(env):
    mcp, router = env
    res = await call(mcp, "stack_raw_api", instance="prowlarr", method="DELETE", path="/indexer/3")
    assert res["dry_run"] is True and not router.calls


async def test_wizarr_create_invitation_body(env):
    mcp, router = env
    base = "https://wizarr.example.test/api"
    router.on("GET", f"{base}/servers", {"servers": [{"id": 1}, {"id": 2}]})
    router.on("POST", f"{base}/invitations", {"message": "ok"})
    await call(mcp, "wizarr_create_invitation", duration_days=30)
    body = json.loads(router.find("POST", "/api/invitations")[0].content)
    assert body == {"server_ids": [1, 2], "expires_in_days": 7, "duration": "30", "unlimited": False}
    await call(mcp, "wizarr_create_invitation", server_ids=[1], expires_in_days=None)
    body = json.loads(router.find("POST", "/api/invitations")[1].content)
    assert body == {"server_ids": [1], "expires_in_days": None, "duration": "unlimited", "unlimited": True}


FILE = {"id": 3, "relativePath": "f.mkv", "size": 1, "dateAdded": "2026-12-22T15:00:00Z", "releaseGroup": "GRP",
        "quality": {"quality": {"name": "WEBRip-2160p"}},
        "mediaInfo": {"audioLanguages": "fre/fre/eng", "subtitles": "fre/eng/fre", "audioStreams": [
            {"language": "fre", "title": "VFF", "codec": "EAC3", "channels": 5.1}, {"language": "eng", "codec": "AC3"}]}}


async def test_radarr_file_languages(env):
    mcp, router = env
    movie = {"id": 7, "title": "Dune", "hasFile": True, "movieFile": FILE}
    base = "https://radarr.example.test/api/v3/movie"
    router.on("GET", base, [movie, {"id": 8, "title": "No file"}, {"id": 9, "title": "Not analyzed", "movieFile": {"id": 4}}])
    router.on("GET", f"{base}/7", movie)
    router.on("GET", f"{base}/8", {"id": 8, "title": "No file"})
    rows = await call(mcp, "radarr_list_movies", instance="radarr")
    assert (rows[0]["file"]["audio"], rows[0]["file"]["subtitles"]) == ("fre/eng", "fre/eng")
    assert "file" not in rows[1] and rows[2]["file"]["audio"] is None
    file = (await call(mcp, "radarr_get_movie", movie_id=7, instance="radarr"))["file"]
    assert file["audio_tracks"] == ["fre, VFF, EAC3 5.1", "eng, AC3"] and file["releaseGroup"] == "GRP"
    assert "file" not in await call(mcp, "radarr_get_movie", movie_id=8, instance="radarr")


async def test_sonarr_episode_languages(env):
    mcp, router = env
    router.on("GET", "https://sonarr.example.test/api/v3/episode", [
        {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "hasFile": True, "episodeFile": FILE},
        {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "hasFile": False}])
    first, second = await call(mcp, "sonarr_episodes", series_id=1, instance="sonarr")
    assert first["release"] is None and first["added"] == "2026-12-22T15:00:00Z" and "added" not in second
    assert (first["audio"], first["subtitles"]) == ("fre/eng", "fre/eng") and "audio" not in second


async def test_history_of_one_episode(env):
    mcp, router = env
    base = "https://sonarr.example.test/api/v3/history"
    router.on("GET", base, {"records": [
        {"id": 1, "date": "2026-01-01", "eventType": "grabbed", "data": {"indexer": "X", "guid": "g"}},
        {"id": 2, "date": "2026-03-01", "eventType": "episodeFileRenamed"},
        {"id": 3, "date": "2026-02-01", "eventType": "episodeFileDeleted", "data": {"reason": "Upgrade"}}]})
    rows = await call(mcp, "arr_history", instance="sonarr", episode_id=5)
    assert [r["id"] for r in rows] == [3, 1] and rows[0]["reason"] == "Upgrade" and "guid" not in rows[1]
    assert router.calls[-1].url.params["episodeId"] == "5"
    router.on("GET", f"{base}/series", [{"id": 4, "date": "2026-01-01", "eventType": "grabbed"}])
    assert len(await call(mcp, "arr_history", instance="sonarr", series_id=1)) == 1
    router.on("GET", "https://radarr.example.test/api/v3/history/movie", [{"id": 5, "date": "x", "eventType": "grabbed"}])
    assert len(await call(mcp, "arr_history", instance="radarr", movie_id=1)) == 1
    with pytest.raises(ToolError, match="movie_id is for Radarr"):
        await call(mcp, "arr_history", instance="sonarr", movie_id=1)


async def test_releases_of_another_episode_are_flagged(env):
    mcp, router = env
    base = "https://sonarr.example.test/api/v3"
    router.on("GET", f"{base}/episode/5", {"seasonNumber": 1, "episodeNumber": 7})
    router.on("GET", f"{base}/release", [
        {"title": "wrong", "approved": True, "mappedSeasonNumber": 3, "mappedEpisodeNumbers": [7]},
        {"title": "good", "approved": False, "mappedSeasonNumber": 1, "mappedEpisodeNumbers": [7]},
        {"title": "pack", "approved": False, "mappedSeasonNumber": 1, "mappedEpisodeNumbers": []}, {"title": "unknown"}])
    rows = {r["title"]: r for r in await call(mcp, "arr_release_search", instance="sonarr", episode_id=5)}
    assert list(rows)[-1] == "wrong" and rows["wrong"]["other_episode"] and rows["wrong"]["episodes"] == "S03E07"
    assert not any("other_episode" in rows[t] for t in ("good", "pack", "unknown"))


async def test_upload_keeps_the_original_and_refuses_other_files(env, tmp_path, monkeypatch):
    mcp, router = env
    folder = tmp_path / "movies" / "Dune"
    folder.mkdir(parents=True)
    monkeypatch.setenv("POSTER_FOLDERS", str(tmp_path / "movies"))
    original = b"\xff\xd8\xff original"
    (folder / "poster.jpg").write_bytes(original)
    base = "https://plex.example.test"
    router.on("POST", f"{base}/library/metadata/123/posters", httpx.Response(200))
    router.on("PUT", f"{base}/library/sections/1/all", httpx.Response(200))
    router.on("GET", f"{base}/library/metadata/123", {"MediaContainer": {"Metadata": [
        {"ratingKey": "123", "type": "movie", "librarySectionID": 1, "Media": [{"Part": [{"file": str(folder / "Dune.mkv")}]}]}]}})
    res = await call(mcp, "plex_upload_artwork_file", rating_key="123", file_path=str(folder / "poster.jpg"), confirm=True)
    assert res["saved"].startswith("saved") and (folder / "poster.jpg").read_bytes() == original
    (tmp_path / "secret.jpg").write_text("TOKEN=abc")
    with pytest.raises(ToolError, match="Not an image"):
        await call(mcp, "plex_upload_artwork_file", rating_key="123", file_path=str(tmp_path / "secret.jpg"))


@pytest.mark.parametrize("hashes", [[], ["all"]])
async def test_qbit_never_targets_every_torrent_by_accident(env, hashes):
    mcp, router = env
    with pytest.raises(ToolError, match="hashes"):
        await call(mcp, "qbit_set_category", hashes=hashes, category="x")
    with pytest.raises(ToolError, match="hashes"):
        await call(mcp, "qbit_tags", hashes=hashes, tags=["x"])
    assert not router.calls


@pytest.mark.parametrize("rules", ["Adding: 1. {Seerr}\n- No raw API", "Adding: 1. {Seerr}\\n- No raw API"])
def test_owner_rules(monkeypatch, rules):
    monkeypatch.setenv("MCP_EXTRA_INSTRUCTIONS", rules)
    text = build_server(Stack(Config({}))).instructions
    assert "Adding: 1. {Seerr}\n- No raw API\n" in text and "alternatives, not steps" in text
    monkeypatch.setenv("MCP_EXTRA_INSTRUCTIONS", " ")
    assert "Rules set by the owner" not in build_server(Stack(Config({}))).instructions
