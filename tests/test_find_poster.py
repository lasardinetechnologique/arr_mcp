"""Automatic search of a poster showing only the title."""

from __future__ import annotations

import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from plex_stack_mcp import posters
from plex_stack_mcp.client import Stack
from plex_stack_mcp.config import Config, InstanceConfig
from plex_stack_mcp.server import build_server
from plex_stack_mcp.state import state

JPEG = b"\xff\xd8\xff"
NOT_OK = {"title_text": "", "other_texts": ["a", "b"], "confidence": 0.9}
TITLES = ["Dune: Part Two", "Dune : Deuxième partie"]


@pytest.mark.parametrize("text, ok", [
    ("DUNE\nDEUXIEME PARTIE", True), ("Dune", True), ("dune: part two", True), ("", False), ("Part", False),
    ("Dune 2024", False), ("Dune Long live the fighters", False),
])
def test_matches_title(text, ok):
    assert posters.matches_title(text, TITLES) is ok


def test_matches_non_latin_title():
    assert posters.matches_title("千と千尋の 神隠し", ["千と千尋の神隠し"])


files: list[str] = []  # video files of the movie


@pytest.fixture
def env(monkeypatch):
    for k, v in {"TMDB_API_KEY": "tk", "OPENROUTER_API_KEY": "ok", "POSTER_LANGUAGES": "fr"}.items():
        monkeypatch.setenv(k, v)
    plex: list[httpx.Request] = []
    files.clear()
    reads: dict[str, dict] = {}  # image content -> what the model answers

    def outside(r: httpx.Request) -> httpx.Response:
        if r.url.host == "api.themoviedb.org":
            assert r.url.params["api_key"] == "tk"
            if r.url.path.endswith("/images"):
                assert r.url.params["include_image_language"] == "fr,en"
                return httpx.Response(200, json={"posters": [
                    {"file_path": "/en.jpg", "iso_639_1": "en", "vote_average": 9},
                    {"file_path": "/fr1.jpg", "iso_639_1": "fr", "vote_average": 5},
                    {"file_path": "/fr2.jpg", "iso_639_1": "fr", "vote_average": 4}]})
            return httpx.Response(200, json={"title": TITLES[0], "original_title": TITLES[0], "original_language": "en",
                "translations": {"translations": [{"iso_639_1": "fr", "data": {"title": TITLES[1]}}]}})
        if r.url.host == "image.tmdb.org":
            return httpx.Response(200, content=JPEG * r.url.path.startswith("/t/p/original") + r.url.path.split("/")[-1].encode(), headers={"content-type": "image/jpeg"})
        body = json.loads(r.content)
        import base64
        image = base64.b64decode(body["messages"][0]["content"][1]["image_url"]["url"].split(",")[1]).decode()
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reads.get(image, NOT_OK))}}]})

    def server(r: httpx.Request) -> httpx.Response:
        plex.append(r)
        if r.url.path.endswith("/posters") and r.method == "GET":
            return httpx.Response(200, json={"MediaContainer": {"Metadata": [{"key": "/a", "ratingKey": "metadata://a", "thumb": "/a"}, {"key": "/b", "ratingKey": "metadata://b", "thumb": "/b", "selected": True}]}})
        if r.url.path == "/photo/:/transcode" and r.url.params["url"] == "/a":
            return httpx.Response(200, content=b"plex-a", headers={"content-type": "image/jpeg"})
        if r.url.params.get("url") == "/b":
            return httpx.Response(200, content=JPEG + b"selected", headers={"content-type": "image/jpeg"})
        if r.url.path == "/photo/:/transcode":
            return httpx.Response(200, content=b"current", headers={"content-type": "image/jpeg"})
        return httpx.Response(200, json={"MediaContainer": {"Metadata": [
            {"ratingKey": "1", "type": "movie", "title": "Dune : Deuxième partie", "year": 2024, "thumb": "/t", "librarySectionID": 1,
             "Media": [{"Part": [{"file": f}]} for f in files],
             "Guid": [{"id": "imdb://tt1"}, {"id": "tmdb://693134"}]}]}})

    monkeypatch.setattr(posters, "transport", httpx.MockTransport(outside))
    cfg = InstanceConfig(name="plex", type="plex", url="https://plex.example.test", token="t")
    yield build_server(Stack(Config({"plex": cfg}), transport=httpx.MockTransport(server))), plex, reads
    state.stack = None


def read(title="Dune", other=(), confidence=0.97):
    return {"title_text": title, "other_texts": list(other), "confidence": confidence}


def writes(plex):
    return [(r.method, r.url.path, r.url.params.get("url")) for r in plex if r.method != "GET"]


async def test_sure_match_is_applied_and_locked(env):
    mcp, plex, reads = env
    reads.update({"fr1.jpg": read(other=["Long live the fighters"]), "fr2.jpg": read(), "en.jpg": read()})
    out = (await mcp.call_tool("plex_find_poster", {"rating_key": "1"})).content
    assert out[0].text.startswith("Applied and locked") and out[1].type == "image"
    assert "POSTER_FOLDERS is not set" in out[0].text  # never silently skipped
    done = writes(plex)
    assert done[0] == ("POST", "/library/metadata/1/posters", "https://image.tmdb.org/t/p/original/fr2.jpg")
    assert done[1][0] == "PUT" and len(done) == 2


async def test_unsure_is_only_proposed(env):
    mcp, plex, reads = env
    reads["plex-a"] = read(title="", other=["a", "b"])
    reads.update({"fr1.jpg": read(other=["2024"]), "fr2.jpg": read(confidence=0.6), "en.jpg": read(title="Arrakis")})
    out = (await mcp.call_tool("plex_find_poster", {"rating_key": "1"})).content
    assert "nothing changed" in out[0].text and "fr2.jpg" in out[1].text and len(out) == 7
    assert not writes(plex)


async def test_current_poster_kept(env):
    mcp, plex, reads = env
    reads["current"] = read()
    out = (await mcp.call_tool("plex_find_poster", {"rating_key": "1", "keep_if_ok": True})).content
    assert "now locked" in out[0].text and [w[0] for w in writes(plex)] == ["PUT"]


async def test_missing_key(env, monkeypatch):
    mcp, _, _ = env
    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(ToolError, match="OPENROUTER_API_KEY"):
        await mcp.call_tool("plex_find_poster", {"rating_key": "1"})


async def test_plex_sources_when_tmdb_is_not_enough(env, monkeypatch):
    mcp, plex, reads = env
    reads["plex-a"] = read(title="Dune Deuxième partie")
    monkeypatch.delenv("TMDB_API_KEY")
    out = (await mcp.call_tool("plex_find_poster", {"rating_key": "1"})).content
    assert out[0].text.startswith("Applied and locked")
    assert writes(plex)[0] == ("PUT", "/library/metadata/1/poster", "metadata://a")


async def test_manual_choice_shows_the_extra_text_before_confirmation(env):
    mcp, plex, reads = env
    reads["plex-a"] = read(title="Les Mésaventures", other=["Joel McCrea"])
    args = {"rating_key": "1", "artwork_key": "metadata://a"}
    out = json.loads((await mcp.call_tool("plex_select_artwork", args)).content[0].text)
    assert out["dry_run"] and out["details"]["text_on_poster"]["other_text"] == ["Joel McCrea"] and not writes(plex)
    with pytest.raises(ToolError, match="Unknown artwork_key"):
        await mcp.call_tool("plex_select_artwork", {"rating_key": "1", "artwork_key": "26", "confirm": True})
    assert not writes(plex)
    await mcp.call_tool("plex_select_artwork", args | {"confirm": True})
    assert writes(plex)[0] == ("PUT", "/library/metadata/1/poster", "metadata://a")


async def test_check_only_reads(env):
    mcp, plex, reads = env
    reads["current"] = read(other=["Brad Pitt"])
    out = (await mcp.call_tool("plex_check_poster", {"rating_key": "1"})).content
    assert "NOT OK" in out[0].text and "Brad Pitt" in out[0].text and out[1].type == "image"
    reads["current"] = read()
    assert ": OK" in (await mcp.call_tool("plex_check_poster", {"rating_key": "1"})).content[0].text
    assert not writes(plex)


async def test_poster_saved_in_every_movie_folder(env, monkeypatch, tmp_path):
    mcp, _, reads = env
    root, other = tmp_path / "movies", tmp_path / "other"
    a, b, outside = root / "Dune {a}", root / "Dune {b}", other / "Dune"
    for d in (a, b, outside):
        d.mkdir(parents=True)
    (root / "link").symlink_to(outside)
    (a / "poster.jpg").write_bytes(b"old")
    (a / "Dune.mkv").write_bytes(b"video")
    files.extend(map(str, [a / "Dune.mkv", b / "Dune.mkv", outside / "Dune.mkv", root / "loose.mkv", root / "link" / "Dune.mkv"]))
    monkeypatch.setenv("POSTER_FOLDERS", str(root))
    reads["fr1.jpg"] = reads["fr2.jpg"] = reads["en.jpg"] = read()
    out = (await mcp.call_tool("plex_find_poster", {"rating_key": "1"})).content[0].text
    assert "File: saved" in out
    assert (a / "poster.jpg").read_bytes() == (b / "poster.jpg").read_bytes() == JPEG + b"fr1.jpg"
    assert sorted(p.name for p in a.iterdir()) == ["Dune.mkv", "poster.jpg"] and (a / "poster.jpg").stat().st_mode & 0o777 == 0o644
    assert not list(outside.iterdir()) and not (root / "poster.jpg").exists()  # outside, or not in its own folder
    (a / "poster.jpg").unlink()
    await mcp.call_tool("plex_save_poster", {"rating_key": "1"})
    assert (a / "poster.jpg").read_bytes() == JPEG + b"selected"
    # chosen by the user: the poster selected in Plex is saved
    await mcp.call_tool("plex_set_artwork_from_url", {"rating_key": "1", "url": "https://x.example.test/p.png", "confirm": True})
    assert (a / "poster.jpg").read_bytes() == JPEG + b"selected"


async def test_folder_problem_is_reported(env, monkeypatch, tmp_path):
    mcp, plex, reads = env
    reads["fr1.jpg"] = reads["fr2.jpg"] = reads["en.jpg"] = read()
    files.append("/elsewhere/Dune/Dune.mkv")
    monkeypatch.setenv("POSTER_FOLDERS", str(tmp_path))
    out = (await mcp.call_tool("plex_find_poster", {"rating_key": "1"})).content[0].text
    assert "Applied and locked" in out and "NOT saved" in out and writes(plex)
