"""HTTP mode (container): access key, Host header, multiple sessions, Docker config."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from plex_stack_mcp.client import Stack
from plex_stack_mcp.config import load_config
from plex_stack_mcp.http_app import build_http_app
from plex_stack_mcp.server import build_server
from plex_stack_mcp.state import state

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
        assert c.get("/healthz").text == "ok"  # public health route


def test_bearer_and_query_key_accepted_behind_proxy_host(stack):
    with _client(stack, ["s3cret"]) as c:
        r = c.post("/mcp", json=INIT, headers={**ACCEPT, "Authorization": "Bearer s3cret"})
        assert r.status_code == 200, r.text  # no more "421 Invalid Host header" behind a reverse proxy
        r = c.post("/mcp?key=s3cret", json=INIT, headers=ACCEPT)
        assert r.status_code == 200, r.text


def test_allowed_hosts_enforced(stack):
    with _client(stack, ["k"], hosts=["mcp.example.test"], base="https://evil.example") as c:
        r = c.post("/mcp", json=INIT, headers={**ACCEPT, "Authorization": "Bearer k"})
        assert r.status_code == 421


def test_second_session_still_works_after_first_ends(stack):
    """The end of one session must not close the clients shared by the others."""
    with _client(stack, ["k"]) as c:
        h = {**ACCEPT, "Authorization": "Bearer k"}
        for _ in range(2):
            r = c.post("/mcp", json=INIT, headers=h)
            assert r.status_code == 200
            sid = r.headers["mcp-session-id"]
            c.delete("/mcp", headers={**h, "mcp-session-id": sid})
        assert state.stack is stack and not stack.clients["sonarr"].http.is_closed


@pytest.fixture(autouse=True)
def _clean_instance_env(monkeypatch):
    import os
    for k in list(os.environ):
        if k == "PLEX_STACK_INSTANCES" or k.startswith(("PROXY_", "SONARR", "RADARR", "PLEX_", "QBIT", "FILMS", "TV_")):
            monkeypatch.delenv(k, raising=False)


def test_env_instances_any_number_and_names(monkeypatch, tmp_path):
    """Instances declared only through environment variables, with free names."""
    secret = tmp_path / "plex_token"
    secret.write_text("ptok\n")
    env = {
        "PLEX_STACK_INSTANCES": "sonarr, sonarr-anime, radarr_4k, films:radarr, qbit:qbittorrent, plex",
        "PROXY_USER": "u", "PROXY_PASSWORD": "p",
        "SONARR_URL": "http://sonarr:8989/", "SONARR_API_KEY": "s1",
        "SONARR_ANIME_URL": "http://sonarr-anime:8989", "SONARR_ANIME_API_KEY": "s2",
        "SONARR_ANIME_READ_ONLY": "true",
        "RADARR_4K_URL": "http://radarr-4k:7878", "RADARR_4K_API_KEY": "r1", "RADARR_4K_BASIC_AUTH": "false",
        "FILMS_URL": "http://films:7878", "FILMS_API_KEY": "r2",
        "FILMS_BASIC_AUTH_USER": "x", "FILMS_BASIC_AUTH_PASSWORD": "y",
        "QBIT_URL": "http://qbittorrent:8080", "QBIT_USERNAME": "admin", "QBIT_PASSWORD": "pw",
        "PLEX_URL": "http://host.docker.internal:32400", "PLEX_TOKEN_FILE": str(secret),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    cfg = load_config()
    assert list(cfg.instances) == ["sonarr", "sonarr-anime", "radarr_4k", "films", "qbit", "plex"]
    i = cfg.instances
    assert [i[n].type for n in i] == ["sonarr", "sonarr", "radarr", "radarr", "qbittorrent", "plex"]
    assert i["sonarr"].url == "http://sonarr:8989" and i["sonarr"].basic_auth == ("u", "p")
    assert i["sonarr-anime"].read_only is True and i["sonarr"].read_only is False
    assert i["radarr_4k"].basic_auth is None
    assert i["films"].basic_auth == ("x", "y")
    assert i["qbit"].username == "admin" and i["qbit"].password == "pw"
    assert i["plex"].token == "ptok"
    # the tools see these names: ambiguity is reported with them
    stack = Stack(cfg)
    with pytest.raises(Exception, match="radarr_4k"):
        stack.get("radarr", None)


@pytest.mark.parametrize("env, message", [
    ({"PLEX_STACK_INSTANCES": "tv:sonarr"}, "set TV_URL"),
    ({"PLEX_STACK_INSTANCES": "tv:sonarr", "TV_URL": "http://s"}, "set TV_API_KEY"),
    ({"PLEX_STACK_INSTANCES": "media:plex", "MEDIA_URL": "http://p"}, "set MEDIA_TOKEN"),
    ({"PLEX_STACK_INSTANCES": "tv:sonarr", "TV_URL": "http://s", "TV_API_KEY": "k", "TV_READ_ONLY": "maybe"},
     "TV_READ_ONLY: expected true or false"),
    ({"PLEX_STACK_INSTANCES": "series4k", "SERIES4K_URL": "http://s"}, "set SERIES4K_TYPE or write 'series4k:<type>'"),
    ({"PLEX_STACK_INSTANCES": "a:nope", "A_URL": "http://s"}, "unknown type 'nope'"),
    ({"PLEX_STACK_INSTANCES": "sonarr-x,sonarr_x"}, "share the variable prefix SONARR_X_"),
    ({"PLEX_STACK_INSTANCES": "sonarr,sonarr"}, "listed twice"),
    ({"PLEX_STACK_INSTANCES": "4k"}, "invalid instance name"),
    ({"PLEX_STACK_INSTANCES": " , "}, "lists no instance"),
])
def test_env_instances_errors(monkeypatch, env, message):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(ValueError, match=re.escape(message)):
        load_config()


def test_explicit_yaml_path_wins_over_env(monkeypatch, tmp_path):
    monkeypatch.setenv("PLEX_STACK_INSTANCES", "sonarr")  # incomplete on purpose: must not be read
    p = tmp_path / "c.yaml"
    p.write_text('instances:\n  tv: {type: sonarr, url: "http://tv", api_key: k}\n', encoding="utf-8")
    assert list(load_config(p).instances) == ["tv"]
