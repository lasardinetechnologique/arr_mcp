"""Posters returned as images, and review of the ones that are not locked."""

from __future__ import annotations

import httpx
import pytest

from plex_stack_mcp.client import Stack
from plex_stack_mcp.config import Config, InstanceConfig
from plex_stack_mcp.server import build_server
from plex_stack_mcp.state import state

LOCKED = {str(i) for i in range(60)}  # the 60 most recent ones are already reviewed


@pytest.fixture
def mcp(monkeypatch):
    monkeypatch.setenv("MCP_EXTRA_INSTRUCTIONS", "Only the title.")

    def handler(r: httpx.Request) -> httpx.Response:
        path = r.url.path
        if path == "/photo/:/transcode":
            if "broken" in r.url.params["url"]:
                return httpx.Response(404)
            return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"})
        if path == "/library/metadata/1/posters":
            rows = [{"ratingKey": f"k{i}", "thumb": "/broken" if i == 1 else f"https://img.example.test/{i}",
                     "provider": "tmdb", "selected": i == 0} for i in range(20)]
        elif path == "/library/sections/3/all":
            rows = [{"ratingKey": str(i)} for i in range(70)]
        else:
            rows = [{"ratingKey": k, "title": f"M{k}", "year": 2000, "thumb": f"/t/{k}",
                     "Field": [{"name": "thumb", "locked": True}] if k in LOCKED else []}
                    for k in path.removeprefix("/library/metadata/").split(",")]
        return httpx.Response(200, json={"MediaContainer": {"Metadata": rows}})

    cfg = InstanceConfig(name="plex", type="plex", url="https://plex.example.test", token="t")
    yield build_server(Stack(Config({"plex": cfg}), transport=httpx.MockTransport(handler)))
    state.stack = None


async def test_view_posters_returns_images(mcp):
    out = (await mcp.call_tool("plex_view_posters", {"rating_key": "1", "limit": 3})).content
    assert [c.type for c in out] == ["text", "text", "image", "text", "text", "text", "image"]
    assert "20 posters" in out[0].text and "key=k0" in out[1].text and "SELECTED" in out[1].text
    assert out[2].mime_type == "image/jpeg"
    assert "unreadable" in out[4].text


async def test_review_skips_locked(mcp):
    out = (await mcp.call_tool("plex_review_posters", {"section_id": "3", "limit": 4, "skip": 1})).content
    keys = [c.text.split()[0] for c in out[1:] if c.type == "text"]
    assert keys == ["rating_key=61", "rating_key=62", "rating_key=63", "rating_key=64"]
    out = (await mcp.call_tool("plex_review_posters", {"section_id": "3", "skip": 10})).content
    assert len(out) == 1 and "Nothing left" in out[0].text


def test_extra_instructions(mcp):
    assert "owner of this server:\nOnly the title.\n" in mcp.instructions
