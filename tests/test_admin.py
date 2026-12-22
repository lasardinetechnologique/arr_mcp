"""Docker, Scrutiny and Tautulli tools."""

from __future__ import annotations

import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from plex_stack_mcp.client import Stack
from plex_stack_mcp.config import Config, InstanceConfig
from plex_stack_mcp.server import build_server
from plex_stack_mcp.state import state


def box(id_, service, network="default", st="running"):
    return {"Id": id_, "State": st, "Status": "Up 2 hours", "Image": "img",
            "Labels": {"com.docker.compose.service": service}, "HostConfig": {"NetworkMode": network}}


def frame(stream, text):
    return bytes([stream, 0, 0, 0]) + len(text).to_bytes(4, "big") + text


@pytest.fixture
def env():
    calls: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        calls.append(r)
        q = r.url.params
        if r.url.host == "docker":
            if r.url.path == "/containers/json":
                assert json.loads(q["filters"]) == {"label": ["com.docker.compose.project=media"]}
                return httpx.Response(200, json=[box("a1", "gluetun"), box("b2", "qbittorrent", "container:a1"),
                                                 box("c3", "sonarr")])
            if r.url.path.endswith("/logs"):
                return httpx.Response(200, content=frame(1, b"\x1b[32mInfo\x1b[0m ok\n") + frame(2, b"Error: disk\n"))
            return httpx.Response(204)
        if r.url.host == "scrutiny":
            if r.url.path == "/api/summary":
                disk = {"device_name": "sda", "model_name": "X", "capacity": 4e12, "device_status": 0}
                return httpx.Response(200, json={"data": {"summary": {
                    "u1": {"device": disk, "smart": {"temp": 35}},
                    "u2": {"device": {**disk, "device_name": "sdb", "device_status": 3}},
                    "u3": {"device": {**disk, "archived": True}}}}})
            return httpx.Response(200, json={
                "data": {"device": {"device_name": "sdb", "device_status": 1}, "smart_results": [
                    {"date": "2026-01-01", "attrs": {}},
                    {"date": "2026-01-02", "temp": 40, "attrs": {"5": {"status": 1, "raw_value": 12}, "9": {"status": 0}}}]},
                "metadata": {"5": {"display_name": "Reallocated Sectors Count"}}})
        assert r.url.path == "/tautulli/api/v2" and q["apikey"] == "tk"
        data = {"get_users_table": {"data": [{"friendly_name": "Al", "plays": 3, "last_seen": 1700000000, "ip_address": "9.9.9.9"}]},
                "get_library_media_info": {"recordsFiltered": 2, "data": [
                    {"title": "A", "play_count": None, "file_size": 5e9, "last_played": None, "added_at": "1700000000"},
                    {"title": "B", "play_count": 2, "file_size": "", "last_played": 1700000000}]},
                "get_home_stats": [{"stat_id": "top_movies", "rows": [{"title": "A", "total_plays": 4, "user": ""}]}]}
        if q["cmd"] not in data:
            return httpx.Response(200, json={"response": {"result": "error", "message": "nope", "data": {}}})
        return httpx.Response(200, json={"response": {"result": "success", "data": data[q["cmd"]]}})

    cfg = {"docker": InstanceConfig("docker", "docker", "http://docker", project="media"),
           "scrutiny": InstanceConfig("scrutiny", "scrutiny", "http://scrutiny"),
           "tautulli": InstanceConfig("tautulli", "tautulli", "http://tautulli/tautulli", api_key="tk")}
    yield build_server(Stack(Config(cfg), transport=httpx.MockTransport(handler))), calls
    state.stack = None


async def call(mcp, name, **args):
    return json.loads((await mcp.call_tool(name, args)).content[0].text)


async def test_docker(env):
    mcp, calls = env
    assert [r["service"] for r in await call(mcp, "docker_containers")] == ["gluetun", "qbittorrent", "sonarr"]
    logs = await call(mcp, "docker_logs", service="sonarr")
    assert logs["lines"] == ["Info ok", "Error: disk"]
    assert (await call(mcp, "docker_logs", service="sonarr", search="error"))["lines"] == ["Error: disk"]
    with pytest.raises(ToolError, match="Unknown service"):
        await call(mcp, "docker_logs", service="other")
    assert (await call(mcp, "docker_restart", service="gluetun"))["dry_run"]
    assert not [r for r in calls if r.method == "POST"]
    done = await call(mcp, "docker_restart", service="gluetun", confirm=True)
    assert done["restarted"] == ["gluetun", "qbittorrent"]
    assert [r.url.path for r in calls if r.method == "POST"] == ["/containers/a1/restart", "/containers/b2/restart"]


async def test_raw_api_is_closed_where_it_leaks_or_deletes(env):
    mcp, _ = env
    with pytest.raises(ToolError, match="secrets"):
        await call(mcp, "stack_raw_api", instance="docker", method="GET", path="/containers/a1/json")
    with pytest.raises(ToolError, match="get_"):
        await call(mcp, "stack_raw_api", instance="tautulli", method="GET", path="/v2", params={"cmd": "delete_history"})


async def test_scrutiny(env):
    mcp, _ = env
    disks = await call(mcp, "scrutiny_disks")
    assert [d["device"] for d in disks] == ["sdb", "sda"] and disks[0]["health"].startswith("FAILED (SMART")
    assert disks[1]["capacity_tb"] == 4 and disks[1]["temp"] == 35
    detail = await call(mcp, "scrutiny_disk_details", disk_id="u2")
    assert detail["abnormal_attributes"] == [{"attribute": "Reallocated Sectors Count", "raw_value": 12}]


async def test_tautulli(env):
    mcp, _ = env
    assert (await call(mcp, "tautulli_stats"))["top_movies"] == [{"title": "A", "total_plays": 4}]
    users = await call(mcp, "tautulli_users")
    assert users[0]["last_seen"].startswith("2023-11-14") and "ip_address" not in users[0]
    unused = await call(mcp, "tautulli_library_usage", section_id="1", never_played=True)
    assert [i["title"] for i in unused["items"]] == ["A"] and unused["items"][0]["size_gb"] == 5
    with pytest.raises(ToolError, match="nope"):
        await call(mcp, "tautulli_history")
