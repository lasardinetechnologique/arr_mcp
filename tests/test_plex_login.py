"""Plex sign-in (PIN flow), offline."""

from __future__ import annotations

import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from plex_stack_mcp.client import Stack
from plex_stack_mcp.config import Config, InstanceConfig

PMS = "plex.example.test"


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_DATA_DIR", str(tmp_path / "data"))
    seen: list[httpx.Request] = []
    pin = {"approved": False, "gone": False, "owner": True}

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        if r.url.host == "plex.tv":
            if r.method == "POST":
                return httpx.Response(201, json={"id": 7, "code": "abc", "authToken": None})
            if pin["gone"]:
                return httpx.Response(404)
            return httpx.Response(200, json={"id": 7, "code": "abc", "authToken": "TOK" if pin["approved"] else None})
        ok = r.url.path == "/identity" or (r.headers.get("X-Plex-Token") == "TOK" and pin["owner"])
        return httpx.Response(200 if ok else 401, json={"MediaContainer": {}})

    def build(token: str | None = None):
        cfg = InstanceConfig(name="plex", type="plex", url=f"https://{PMS}", token=token,
                             headers={"X-Proxy": "secret"}, basic_auth=("proxy", "pw"))
        return Stack(Config({"plex": cfg}), transport=httpx.MockTransport(handler)).clients["plex"]

    build.seen, build.pin, build.file = seen, pin, tmp_path / "data" / "plex-plex.json"
    return build


async def test_full_flow_and_restart(make):
    c = make()
    await c.get("/identity")
    with pytest.raises(ToolError, match="plex_login"):
        await c.get("/library/sections")
    first = await c.plex_auth.login(c)
    assert first["status"] == "pending" and "code=abc" in first["url"]
    assert (await c.plex_auth.login(c))["url"] == first["url"]
    make.pin["approved"] = True
    done = await c.plex_auth.login(c)
    assert done["status"] == "linked" and "TOK" not in json.dumps(done)
    assert make.file.stat().st_mode & 0o777 == 0o600
    await c.get("/library/sections")
    again = make()
    await again.get("/library/sections")
    assert again.plex_auth.client_id == c.plex_auth.client_id
    for r in make.seen:
        if r.url.host == "plex.tv":
            assert "authorization" not in r.headers and "x-proxy" not in r.headers


async def test_non_owner_is_rejected(make):
    c = make()
    await c.plex_auth.login(c)
    make.pin.update(approved=True, owner=False)
    with pytest.raises(ToolError, match="401"):
        await c.plex_auth.login(c)
    assert c.plex_auth.token is None and "TOK" not in make.file.read_text()


async def test_expired_pin_restarts(make):
    c = make()
    await c.plex_auth.login(c)
    make.pin["gone"] = True
    assert (await c.plex_auth.login(c))["status"] == "pending"


async def test_configured_token_wins(make):
    c = make(token="TOK")
    assert c.plex_auth is None
    await c.get("/library/sections")
    assert not make.file.exists()
