"""Mode HTTP (conteneur) : clé d'accès, en-tête Host, sessions multiples, config Docker."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from plex_stack_mcp.client import Stack
from plex_stack_mcp.config import load_config
from plex_stack_mcp.http_app import build_http_app
from plex_stack_mcp.server import build_server
from plex_stack_mcp.state import state

ROOT = Path(__file__).resolve().parents[1]
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def stack(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text('instances:\n  sonarr: {url: "https://sonarr.example.test", api_key: k}\n', encoding="utf-8")
    router = lambda req: httpx.Response(200, json={"version": "5.0"})  # noqa: E731
    s = Stack(load_config(p), transport=httpx.MockTransport(router))
    yield s
    state.stack = None


def _client(stack, tokens, hosts=None, base="https://mcp.example.test"):
    app = build_http_app(build_server(stack), tokens, hosts)
    return TestClient(app, base_url=base)


def test_requires_token(stack):
    with _client(stack, ["s3cret"]) as c:
        assert c.post("/mcp", json=INIT, headers=ACCEPT).status_code == 401
        bad = {**ACCEPT, "Authorization": "Bearer nope"}
        assert c.post("/mcp", json=INIT, headers=bad).status_code == 401
        assert c.get("/healthz").text == "ok"  # route de santé publique


def test_bearer_and_query_key_accepted_behind_proxy_host(stack):
    with _client(stack, ["s3cret"]) as c:
        r = c.post("/mcp", json=INIT, headers={**ACCEPT, "Authorization": "Bearer s3cret"})
        assert r.status_code == 200, r.text  # plus de « 421 Invalid Host header » derrière un reverse proxy
        r = c.post("/mcp?key=s3cret", json=INIT, headers=ACCEPT)
        assert r.status_code == 200, r.text


def test_allowed_hosts_enforced(stack):
    with _client(stack, ["k"], hosts=["mcp.example.test"], base="https://evil.example") as c:
        r = c.post("/mcp", json=INIT, headers={**ACCEPT, "Authorization": "Bearer k"})
        assert r.status_code == 421


def test_second_session_still_works_after_first_ends(stack):
    """La fin d'une session ne doit pas fermer les clients partagés par les autres."""
    with _client(stack, ["k"]) as c:
        h = {**ACCEPT, "Authorization": "Bearer k"}
        for _ in range(2):
            r = c.post("/mcp", json=INIT, headers=h)
            assert r.status_code == 200
            sid = r.headers["mcp-session-id"]
            c.delete("/mcp", headers={**h, "mcp-session-id": sid})
        assert state.stack is stack and not stack.clients["sonarr"].http.is_closed


def test_docker_config_defaults_and_empty_basic_auth(monkeypatch):
    for k in ("SONARR", "SONARR_ANIME", "RADARR", "RADARR_REMUX", "PROWLARR", "SEERR", "WIZARR"):
        monkeypatch.setenv(f"{k}_API_KEY", "x")
    monkeypatch.setenv("QBT_PASSWORD", "x")
    monkeypatch.setenv("PLEX_TOKEN", "x")
    monkeypatch.delenv("PROXY_USER", raising=False)
    for k in ("SONARR", "SONARR_ANIME", "RADARR", "RADARR_REMUX", "PROWLARR", "QBT", "SEERR", "WIZARR"):
        monkeypatch.setenv(f"{k}_URL", f"http://{k.lower()}.internal")
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989/sonarr")
    cfg = load_config(ROOT / "config.docker.yaml")
    assert cfg.instances["sonarr"].url == "http://sonarr:8989/sonarr"
    assert cfg.instances["sonarr"].basic_auth is None
    assert cfg.instances["plex"].url == "http://host.docker.internal:32400"
    monkeypatch.setenv("PROXY_USER", "u")
    monkeypatch.setenv("PROXY_PASSWORD", "p")
    cfg = load_config(ROOT / "config.docker.yaml")
    assert cfg.instances["radarr"].basic_auth == ("u", "p")
    assert cfg.instances["plex"].basic_auth is None and cfg.instances["seerr"].basic_auth is None
