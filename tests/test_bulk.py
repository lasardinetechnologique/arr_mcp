from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from test_server import call, env  # noqa: F401

from plex_stack_mcp.services import bulk

PLEX = "https://plex.example.test"
JPEG = b"\xff\xd8\xff"
POSTERS = """SELECT p.ratingKey AS rating_key, f.path AS file_path, p.title AS label
             FROM p JOIN f ON f.folder = p.folder ORDER BY p.title"""


class Plex:
    """Movies with their uploaded poster and lock."""

    def __init__(self, router, root) -> None:
        self.posters: dict[str, bytes] = {}
        self.locked: set[str] = set()
        self.accept_lock = True
        self.items = []
        for i in range(1, 13):
            folder = root / f"Film {i:02}"
            folder.mkdir(parents=True)
            (folder / "poster.jpg").write_bytes(JPEG + str(i).encode())
            self.items.append({"ratingKey": str(i), "title": f"Film {i:02}", "type": "movie", "librarySectionID": 1,
                               "Media": [{"Part": [{"file": str(folder / "film.mkv")}]}]})
            router.on("GET", f"{PLEX}/library/metadata/{i}", lambda r, i=i: self.item(i))
            router.on("POST", f"{PLEX}/library/metadata/{i}/posters", lambda r, i=i: self.upload(i, r))
        router.on("PUT", f"{PLEX}/library/sections/1/all", self.lock)
        router.on("GET", f"{PLEX}/library/sections/1/all", lambda r: {"MediaContainer": {"Metadata": self.items}})

    def item(self, i):
        locked = {"Field": [{"name": "thumb", "locked": True}]} if str(i) in self.locked else {}
        return {"MediaContainer": {"Metadata": [self.items[i - 1] | locked]}}

    def upload(self, i, request):
        self.posters[str(i)] = request.content
        return httpx.Response(200)

    def lock(self, request):
        assert request.url.params["thumb.locked"] == "1"
        if self.accept_lock:
            self.locked.add(request.url.params["id"])
        return httpx.Response(200)


@pytest.fixture
def library(env, tmp_path, monkeypatch):  # noqa: F811
    mcp, router = env
    root = tmp_path / "movies"
    plex = Plex(router, root)
    monkeypatch.setenv("MEDIA_FOLDERS", str(root))
    for store in (bulk.selections, bulk.plans, bulk.jobs):
        store.clear()
    return mcp, router, plex, root


async def select(mcp, root, sql=POSTERS):
    return await call(mcp, "stack_query", sql=sql, tables={
        "p": {"instance": "plex", "path": "/library/sections/1/all"}, "f": {"folder": str(root), "pattern": "poster.jpg"}})


async def test_every_poster_is_applied_and_locked(library):
    mcp, _, plex, root = library
    res = await select(mcp, root)
    args = {"selection": res["selection"], "tool": "plex_upload_artwork_file"}
    preview = await call(mcp, "bulk_run", **args)
    details = preview["details"]
    assert preview["dry_run"] and details["names"].startswith("12 items: Film 01, Film 02") and not plex.posters
    assert "locked" in details["replaces"] and "WHOLE" in details["service_warning"]
    # What changes in between has no effect: the approved list is the one that is processed
    plex.items.append(plex.items[0] | {"ratingKey": "99"})
    done = await call(mcp, "bulk_run", **args, confirm=True)
    assert done["status"] == "finished" and done["outcomes"] == {"ok": {"count": 12}}
    assert plex.posters == {str(i): JPEG + str(i).encode() for i in range(1, 13)} and len(plex.locked) == 12
    plex.posters.clear()
    assert (await call(mcp, "bulk_run", **args, confirm=True))["job_id"] == done["job_id"] and not plex.posters


async def test_a_lock_that_does_not_hold_is_reported(library):
    mcp, _, plex, root = library
    plex.accept_lock = False
    args = {"selection": (await select(mcp, root))["selection"], "tool": "plex_upload_artwork_file"}
    await call(mcp, "bulk_run", **args)
    outcome = (await call(mcp, "bulk_run", **args, confirm=True))["outcomes"]["applied_but_not_locked"]
    assert outcome["count"] == 12 and outcome["selection"] in bulk.selections


@pytest.mark.parametrize(("sql", "tool", "args", "message"), [
    (POSTERS, "plex_upload_artwork_file", {"lock": False}, "always true"),
    (POSTERS, "plex_upload_artwork_file", {"nope": 1}, "no parameter nope"),
    (POSTERS, "radarr_delete_movie", {}, "cannot be run in bulk"),
    (POSTERS, "bulk_run", {}, "cannot be run in bulk"),
    ("SELECT title AS label FROM p", "plex_refresh_item", {}, "needs a column rating_key"),
    ("SELECT NULL AS rating_key FROM p", "plex_refresh_item", {}, "empty values"),
    ("SELECT 1 AS rating_key, title AS label, title AS instance FROM p", "plex_refresh_item", {}, "Unknown instance|Two different"),
    ("SELECT ratingKey AS movie_ids FROM p", "radarr_search", {"instance": "radarr_remux"}, "read-only|whole number"),
])
async def test_refusals(library, sql, tool, args, message):
    mcp, _, plex, root = library
    selection = (await select(mcp, root, sql))["selection"]
    with pytest.raises(ToolError, match=message):
        await call(mcp, "bulk_run", selection=selection, tool=tool, args=args)
    assert not plex.posters and not bulk.jobs


async def test_nothing_runs_without_a_preview(library):
    mcp, _, plex, root = library
    selection = (await select(mcp, root))["selection"]
    with pytest.raises(ToolError, match="Nothing was done"):
        await call(mcp, "bulk_run", selection=selection, tool="plex_upload_artwork_file", confirm=True)
    with pytest.raises(ToolError, match="Unknown or expired"):
        await call(mcp, "bulk_run", selection="sel_00000000", tool="plex_upload_artwork_file")
    assert "selection" not in await select(mcp, root, "SELECT * FROM p WHERE 0")


async def test_failures_can_be_retried(library):
    mcp, _, plex, root = library
    args = {"selection": (await select(mcp, root))["selection"], "tool": "plex_upload_artwork_file"}
    (root / "Film 03" / "poster.jpg").unlink()
    assert "1 files not found" in (await call(mcp, "bulk_run", **args))["details"]["problem"]
    failed = (await call(mcp, "bulk_run", **args, confirm=True))["outcomes"]["failed"]
    assert failed["count"] == 1 and failed["names"] == ["Film 03"] and "File not found" in str(failed["reasons"])
    (root / "Film 03" / "poster.jpg").write_bytes(JPEG)
    again = args | {"selection": failed["selection"]}
    await call(mcp, "bulk_run", **again)
    assert (await call(mcp, "bulk_run", **again, confirm=True))["outcomes"] == {"ok": {"count": 1}}


async def test_stops_after_repeated_failures(library, monkeypatch):
    mcp, router, _, root = library
    monkeypatch.setattr(bulk, "MAX_FAILURES_IN_A_ROW", 3)
    for i in range(1, 13):
        router.on("POST", f"{PLEX}/library/metadata/{i}/posters", httpx.Response(500))
    args = {"selection": (await select(mcp, root))["selection"], "tool": "plex_upload_artwork_file"}
    await call(mcp, "bulk_run", **args)
    res = await call(mcp, "bulk_run", **args, confirm=True)
    assert res["status"].startswith("stopped") and res["outcomes"]["not_done"]["count"] >= 8


async def test_searches_are_chunked_followed_and_cancelled(library, monkeypatch):
    mcp, router, *_ = library
    monkeypatch.setattr(bulk, "FIRST_WAIT", 0.05)
    monkeypatch.setattr(bulk, "NEXT_WAIT", 0.05)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(bulk.asyncio, "sleep", lambda s: real_sleep(0.01))
    radarr, status, sent = "https://radarr.example.test/api/v3", ["started"], []
    router.on("GET", f"{radarr}/movie", [{"id": i, "title": f"M{i}"} for i in range(1, 26)])
    router.on("POST", f"{radarr}/command", lambda r: sent.append(json.loads(r.content)["movieIds"]) or {"id": 5})
    router.on("GET", f"{radarr}/command/5", lambda r: {"id": 5, "status": status[0]})
    res = await call(mcp, "stack_query", tables={"m": {"instance": "radarr", "path": "/movie"}}, limit=2,
                     sql="SELECT id AS movie_ids, title AS label FROM m")
    assert res["total"] == 25 and len(res["rows"]) == 2
    args = {"selection": res["selection"], "tool": "radarr_search", "args": {"instance": "radarr"}}
    await call(mcp, "bulk_run", **args)
    job = await call(mcp, "bulk_run", **args, confirm=True)
    assert job["status"] == "running" and sent == [list(range(1, 11))]
    assert (await call(mcp, "bulk_job"))[0]["job_id"] == job["job_id"]
    await call(mcp, "bulk_job", job_id=job["job_id"], cancel=True)
    status[0] = "completed"
    await bulk.jobs[job["job_id"]].task
    res = await call(mcp, "bulk_job", job_id=job["job_id"])
    assert res["status"] == "cancelled" and res["outcomes"]["ok"]["count"] == 10 and res["outcomes"]["not_done"]["count"] == 15
    assert len(sent) == 1
    with pytest.raises(ToolError, match="Unknown job"):
        await call(mcp, "bulk_job", job_id="job_x")


async def test_policies_match_the_tools(library):
    mcp, *_ = library
    tools = {t.name: t.input_schema["properties"] for t in await mcp.list_tools()}
    for name, policy in bulk.TOOLS.items():
        assert {policy.item, *policy.forced} <= set(tools[name])
        assert ("confirm" in tools[name]) == ("confirm" in policy.forced)
        assert (tools[name][policy.item].get("type") == "array") == (policy.chunk > 1)
