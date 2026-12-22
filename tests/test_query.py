from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from test_server import call, env  # noqa: F401

from plex_stack_mcp.services import query

RADARR = "https://radarr.example.test/api/v3"
MOVIES = {"m": {"instance": "radarr", "path": "/movie"}}


@pytest.fixture
def library(env, tmp_path, monkeypatch):  # noqa: F811
    mcp, router = env
    root = tmp_path / "movies"
    for title, files in (("Dune", ["Dune.mkv", "Poster.JPG"]), ("Heat", ["Heat.mkv"]), ("Gone", [])):
        (root / title).mkdir(parents=True)
        for f in files:
            (root / title / f).write_bytes(b"x")
    monkeypatch.setenv("MEDIA_FOLDERS", str(root))
    router.on("GET", f"{RADARR}/movie", [
        {"id": i, "title": t, "path": str(root / t), "hasFile": t != "Gone", "tags": [i], "apiKey": "hidden",
         "movieFile": {"mediaInfo": {"audioLanguages": a}}, "url": "https://x/dl?apikey=hidden&id=1",
         "fields": [{"name": "passkey", "value": "hidden"}]}
        for i, (t, a) in enumerate([("Dune", "fre/eng"), ("Heat", "eng"), ("Gone", None)], 1)])
    return mcp, router, root


async def test_join_api_and_files(library):
    mcp, _, root = library
    tables = MOVIES | {"f": {"folder": str(root), "pattern": "*poster.*"}}
    sql = "SELECT title FROM m WHERE hasFile AND path NOT IN (SELECT folder FROM f)"
    res = await call(mcp, "stack_query", tables=tables, sql=sql)
    assert list(res)[:2] == ["selection", "total"] and res.pop("selection").startswith("sel_") and res.pop("total") == 1
    assert res == {"columns": ["title"], "rows": [["Heat"]], "table_rows": {"m": 3, "f": 1}}


async def test_schema_nested_values_and_limit(library):
    mcp, *_ = library
    schema = (await call(mcp, "stack_query", tables=MOVIES))["tables"]["m"]
    assert schema["example"]["movieFile_mediaInfo_audioLanguages"] == "fre/eng"
    assert schema["rows"] == 3 and "movieFile_mediaInfo_audioLanguages" in schema["columns"]
    res = await call(mcp, "stack_query", tables=MOVIES, limit=1,
                     sql="SELECT title, j.value FROM m, json_each(tags) j WHERE movieFile_mediaInfo_audioLanguages LIKE '%eng%'")
    assert res["rows"] == [["Dune", 1]] and res["total"] == 2 and "first 1" in res["truncated"]


async def test_credentials_are_masked(library):
    mcp, *_ = library
    assert "hidden" not in str(await call(mcp, "stack_query", tables=MOVIES, sql="SELECT * FROM m"))
    assert "hidden" not in str(await call(mcp, "stack_query", tables=MOVIES))


@pytest.mark.parametrize("sql", [
    "DELETE FROM m", "DROP TABLE m", "ATTACH '/tmp/x.db' AS x", "PRAGMA table_info(m)", "SELECT load_extension('x')",
    "SELECT 1; SELECT 2", "SELECT nope FROM m", "SELECT zeroblob(900000000)", "VACUUM INTO '/tmp/x.db'",
    "SELECT writefile('/tmp/x', 'x')", "SELECT readfile('/etc/passwd')", "CREATE TABLE z (a)"])
async def test_only_select(library, sql):
    mcp, *_ = library
    with pytest.raises(ToolError):
        await call(mcp, "stack_query", tables=MOVIES, sql=sql)


async def test_endless_query_is_stopped(library, monkeypatch):
    monkeypatch.setattr(query, "SQL_SECONDS", 0.2)
    mcp, *_ = library
    with pytest.raises(ToolError, match="takes more than"):
        await call(mcp, "stack_query", tables=MOVIES, sql="WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n) SELECT max(i) FROM n")


async def test_rows_are_found_and_missing_pages_reported(library):
    mcp, router, _ = library
    router.on("GET", "https://plex.example.test/library/sections/1/all",
              {"MediaContainer": {"totalSize": 9, "Metadata": [{"title": "A", "Media": [{"id": 1}]}, {"title": "B"}]}})
    table = {"instance": "plex", "path": "/library/sections/1/all"}
    res = await call(mcp, "stack_query", tables={"p": table}, sql="SELECT count(*) FROM p")
    assert res["rows"] == [[2]] and "2 rows out of 9" in res["notes"]["p"][0]
    assert await call(mcp, "stack_query", tables={"p": table | {"rows": "MediaContainer.Metadata"}}, sql="SELECT 1")
    with pytest.raises(ToolError, match="MediaContainer"):
        await call(mcp, "stack_query", tables={"p": table | {"rows": "nope"}})


@pytest.mark.parametrize("table", [{"folder": "/etc"}, {"instance": "radarr"}, {"instance": "nope", "path": "/x"}, {}])
async def test_invalid_tables(library, table):
    mcp, *_ = library
    with pytest.raises(ToolError):
        await call(mcp, "stack_query", tables={"t": table})


async def test_example_skips_empty_values(library):
    mcp, router, _ = library
    router.on("GET", f"{RADARR}/movie", [{"id": 1, "x": None}, {"id": 2, "x": {"lang": "fre"}}])
    assert (await call(mcp, "stack_query", tables=MOVIES))["tables"]["m"]["example"] == {"id": "1", "x_lang": "fre"}
