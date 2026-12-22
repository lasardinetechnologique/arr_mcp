"""Analysis of downloaded files and manual import."""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from plex_stack_mcp import media
from plex_stack_mcp.client import Stack
from plex_stack_mcp.config import Config, InstanceConfig
from plex_stack_mcp.server import build_server
from plex_stack_mcp.state import state


def info(w=3840, h=1600, codec="HEVC", hdr="HDR10", audio=("fr", "en"), subs=(), minutes=120.0, **kw):
    track = lambda lang: {"language": lang, "title": None}  # noqa: E731
    return {"video": {"codec": codec, "width": w, "height": h, "hdr": hdr}, "minutes": minutes,
            "audio": [track(x) for x in audio], "subtitles": [track(x) for x in subs]} | kw


@pytest.mark.parametrize("name, content, expected", [
    ("Film.2024.MULTi.VFF.2160p.HDR10.x265-A.mkv", info(), None),
    ("Film.2024.2160p.x265.mkv", info(w=1920, h=800), "real size is 1920x800"),
    ("Film.2024.1080p.x265.mkv", info(w=1440, h=1080), None),  # 4:3
    ("Film.2024.1080p.x264.mkv", info(), "real codec is HEVC"),
    ("Film.2024.HDR.mkv", info(hdr=None), "SDR"),
    ("Film.2024.TRUEFRENCH.mkv", info(audio=("en",)), "no French audio track"),
    ("Film.2024.FRENCH.mkv", info(audio=(None,)), "not labelled"),
    ("Film.2024.MULTi.mkv", info(audio=("en",)), "single audio track"),
    ("Film.2024.VOSTFR.mkv", info(audio=("en",)), "no French subtitle"),
    ("Film.2024.mkv", info(minutes=3), "sample"),
    ("Film.2024.mkv", info(minutes=240), "wrong title"),
    ("Film.2024.mkv", info(truncated=True), "truncated"),
    ("Film.2024.mkv", {"video": None}, "fake"),
])
def test_findings(name, content, expected):
    problems = media.findings(name, content, 120)
    assert expected in " ".join(problems) if expected else problems == []


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDIA_FOLDERS", str(tmp_path / "dl"))
    (tmp_path / "dl").mkdir()
    sent: list[dict] = []
    path = str(tmp_path / "dl" / "Dune.2024.1080p.mkv")
    quality = {"quality": {"id": 7, "name": "Bluray-1080p"}}
    file = {"path": path, "size": 5, "folderName": "Dune.2024", "quality": quality, "languages": [{"id": 2, "name": "French"}],
            "releaseGroup": "A", "indexerFlags": 0, "rejections": [{"reason": "Not an upgrade", "type": "permanent"}]}
    movie = {"id": 5, "title": "Dune", "year": 2024, "runtime": 166}  # Radarr leaves out hasFile here

    def answer(r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("/command"):
            sent.append(json.loads(r.content))
            return httpx.Response(201, json={"id": 9, "status": "queued"})
        if r.url.path.endswith("/queue"):
            return httpx.Response(200, json={"records": [
                {"title": "Dune", "downloadId": "AB", "trackedDownloadState": "importBlocked"},
                {"title": "Dune", "downloadId": "AB", "trackedDownloadState": "importBlocked"},
                {"title": "Other", "downloadId": "CD", "trackedDownloadState": "downloading"}]})
        if r.url.path.endswith("/movie/5"):
            return httpx.Response(200, json=movie | {"hasFile": True})
        if r.url.path.endswith("/movie/6"):
            return httpx.Response(200, json=movie | {"id": 6, "title": "Dune 2", "hasFile": False})
        if r.url.path.endswith("/manualimport"):
            known = {"movie": movie} if "radarr" in r.url.host else {}
            return httpx.Response(200, json=[file | known])
        return httpx.Response(404)

    cfg = {n: InstanceConfig(name=n, type=n, url=f"https://{n}.example.test", api_key="k") for n in ("radarr", "sonarr")}
    yield build_server(Stack(Config(cfg), transport=httpx.MockTransport(answer))), sent, path
    state.stack = None


async def call(mcp, name, **args):
    return json.loads((await mcp.call_tool(name, args)).content[0].text)


async def test_check_blocked_downloads(env, monkeypatch):
    mcp, sent, path = env
    open(path, "wb").write(b"video")
    monkeypatch.setattr(media, "_parse", lambda p: [
        {"track_type": "General", "duration": 166 * 60000}, {"track_type": "Video", "format": "HEVC", "width": 1280, "height": 536}])
    [d] = (await call(mcp, "arr_import_check", instance="radarr"))["downloads"]
    [f] = d["files"]
    assert d["download_id"] == "AB" and f["refused_because"] == ["Not an upgrade"]
    assert f["recognised_as"] == {"movie_id": 5, "title": "Dune (2024)", "replaces_existing_file": True}
    assert f["content"]["problems"] == ["name says 1080p, real size is 1280x536", "no audio track"]
    assert not sent


async def test_import_needs_confirmation_and_keeps_the_original(env):
    mcp, sent, path = env
    args = {"instance": "radarr", "download_id": "AB", "paths": [path]}
    out = await call(mcp, "arr_import_files", movie_id=6, **args)
    assert out["dry_run"] and out["details"]["files"][0]["will_be_imported_as"]["title"] == "Dune 2 (2024)" and not sent
    await call(mcp, "arr_import_files", confirm=True, **args)
    [cmd] = sent
    assert cmd["name"] == "ManualImport" and cmd["importMode"] == "copy"
    assert cmd["files"][0]["movieId"] == 5 and cmd["files"][0]["downloadId"] == "AB"


@pytest.mark.parametrize("args", [
    {"instance": "radarr", "download_id": "AB", "paths": ["/etc/passwd"]},
    {"instance": "radarr", "paths": ["x"]},
    {"instance": "sonarr", "download_id": "AB", "paths": [None]},  # series not recognised
])
async def test_import_refused(env, args):
    mcp, sent, path = env
    args["paths"] = [p or path for p in args["paths"]]
    with pytest.raises(ToolError):
        await mcp.call_tool("arr_import_files", args | {"confirm": True})
    assert not sent


async def test_files(env, tmp_path):
    mcp, _, _ = env
    dl = tmp_path / "dl"
    (dl / "a").mkdir()
    (dl / "a" / "new.mkv").write_bytes(b"1")
    (dl / "a" / "done.mkv").write_bytes(b"1")
    os.link(dl / "a" / "done.mkv", tmp_path / "library.mkv")
    (dl / "virus.exe").write_bytes(b"1")
    (tmp_path / "secret.mkv").write_bytes(b"1")
    (dl / "link").symlink_to(tmp_path)
    (dl / "link.mkv").symlink_to(tmp_path / "secret.mkv")
    rows = {f["path"]: f for f in (await call(mcp, "media_files", path=str(dl)))["files"]}
    assert "executable" in rows["virus.exe"]["warning"] and rows["a"]["folder"]
    out = await call(mcp, "media_files", path=str(dl), recursive=True, videos_only=True, only_unlinked=True)
    assert [f["path"] for f in out["files"]] == ["a/new.mkv"]
    for bad in (tmp_path, dl / "..", dl / "link", dl / "link.mkv", "dl"):
        with pytest.raises(ToolError, match="Outside"):
            await mcp.call_tool("media_files", {"path": str(bad)})
    with pytest.raises(ToolError, match="Outside"):
        await mcp.call_tool("media_analyze", {"path": str(dl / "link.mkv")})


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
async def test_screenshots(env, tmp_path):
    mcp, _, _ = env
    video = tmp_path / "dl" / "it's 100% [a].mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=1920x800:r=5:d=12", "-c:v", "mpeg4", str(video)],
                   check=True)
    out = (await mcp.call_tool("media_screenshots", {"path": str(video), "count": 2})).content
    assert [c.type for c in out] == ["text", "image", "text", "image"] and out[1].data != out[3].data
    out = (await mcp.call_tool("media_screenshots", {"path": str(video), "at_minutes": [9]})).content
    assert "no readable frame" in out[0].text and len(out) == 1
    with pytest.raises(ToolError, match="Outside"):
        await mcp.call_tool("media_screenshots", {"path": "/etc/passwd"})


@pytest.mark.parametrize(("real", "replaces"), [({5: True}, True), ({5: False}, False), ({}, True)])
@pytest.mark.parametrize("many", [False, True])
async def test_existing_file_is_checked_on_the_movie(real, replaces, many):
    """When in doubt, a file would be replaced: the client must ask."""
    from plex_stack_mcp.client import ServiceClient
    from plex_stack_mcp.services.imports import _candidates, _target

    movies = [{"id": i, "hasFile": h} for i, h in real.items()]

    def answer(r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("/manualimport"):
            return httpx.Response(200, json=[{"movie": {"id": i}} for i in ([5, *range(100, 130)] if many else [5])])
        if r.url.path.endswith("/movie"):
            return httpx.Response(200, json=movies)
        return httpx.Response(200, json=movies[0]) if movies and r.url.path.endswith("/movie/5") else httpx.Response(404)

    cfg = InstanceConfig(name="radarr", type="radarr", url="https://radarr.example.test", api_key="k")
    files = await _candidates(ServiceClient(cfg, httpx.MockTransport(answer)), "AB", None)
    assert _target(files[0])["replaces_existing_file"] is replaces
