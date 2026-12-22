"""Read-only SQL over what the services and the media folders contain, for questions about many items at once."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import sqlite3
import time
from pathlib import Path, PurePosixPath
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from .. import media
from ..client import tool
from ..state import state
from . import bulk

MAX_FILES = 500_000
MAX_COLUMNS = 400
FILES_SECONDS = 90
SQL_SECONDS = 20
MAX_VALUE = 20_000_000  # bytes: no single value can exhaust the memory
FILE_COLUMNS = ["folder", "name", "path", "extension", "size", "modified", "links"]
SECRET_KEY = re.compile(r"api_?key|password|passkey|secret|token|cookie", re.IGNORECASE)
SECRET_IN_URL = re.compile(r"((?:api_?key|passkey|password|token|secret|auth)=)[^&\s\"']+", re.IGNORECASE)
TOTALS = ("totalRecords", "totalSize", "recordsFiltered")
ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}


class Table(BaseModel):
    """Either an API route (instance + path) or files (folder)."""

    model_config = ConfigDict(extra="forbid")

    instance: str | None = Field(None, description="Instance to read, see stack_instances")
    path: str | None = Field(None, description="GET route, as for stack_raw_api, e.g. /movie")
    params: dict[str, Any] | None = Field(None, description="Query parameters; ask for a page large enough to get everything")
    rows: str | None = Field(None, description="Where the list is in the answer, e.g. MediaContainer.Metadata "
                                               "(default: the longest list found)")
    folder: str | None = Field(None, description="Folder whose files are listed, subfolders included")
    pattern: str = Field("*", description="Only the files with such a name, case ignored, e.g. poster.* or *.srt")


def _clean(value: Any) -> Any:
    """Without credentials: SQL could take them apart, so that nothing downstream would recognise them."""
    if isinstance(value, str):
        return SECRET_IN_URL.sub(r"\1[redacted]", value)
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if not isinstance(value, dict):
        return value
    out = {k: "[redacted]" if isinstance(v, str) and v and SECRET_KEY.search(k) else _clean(v) for k, v in value.items()}
    if isinstance(out.get("name"), str) and SECRET_KEY.search(out["name"]) and out.get("value"):
        out["value"] = "[redacted]"  # *arr settings: {"name": "apiKey", "value": "..."}
    return out


def _find_rows(data: Any, where: str | None) -> list:
    if where:
        for key in where.split("."):
            if not isinstance(data, dict) or key not in data:
                raise ToolError(f"No '{where}' in the answer. Keys: {sorted(data)[:30] if isinstance(data, dict) else 'none'}")
            data = data[key]
    elif isinstance(data, dict):
        lists, level = [], [data]
        for _ in range(4):
            values = [v for d in level for v in d.values()]
            lists += [v for v in values if isinstance(v, list) and v and isinstance(v[0], dict)]
            level = [v for v in values if isinstance(v, dict)]
        data = max(lists, key=len, default=data)
    return data if isinstance(data, list) else [data]


def _total(data: Any) -> int | None:
    """How many items exist, according to a paginated answer."""
    for d in (data, *(data.values() if isinstance(data, dict) else ())):
        if isinstance(d, dict):
            for key in TOTALS:
                if isinstance(d.get(key), int):
                    return d[key]
    info = data.get("pageInfo") if isinstance(data, dict) else None
    return info.get("results") if isinstance(info, dict) and isinstance(info.get("results"), int) else None


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """{"a": {"b": 1}, "c": [2]} -> {"a_b": 1, "c": "[2]"}"""
    if not isinstance(value, dict):
        value = {"value": value}
    out: dict[str, Any] = {}
    for k, v in value.items():
        name = prefix + re.sub(r"\W", "_", str(k))
        if isinstance(v, dict):
            out |= _flatten(v, f"{name}_")
        elif isinstance(v, list):
            out[name] = json.dumps(v, ensure_ascii=False)
        elif isinstance(v, int) and not isinstance(v, bool) and abs(v) >= 2**63:
            out[name] = str(v)
        else:
            out[name] = v
    return out


def _files(folder: str, pattern: str) -> tuple[list[dict], list[str]]:
    base = media.allowed(folder)
    if not base.is_dir():
        raise ToolError(f"Not a folder: {folder}")
    rows: list[dict] = []
    unreadable: list[str] = []
    deadline = time.monotonic() + FILES_SECONDS
    match = re.compile(fnmatch.translate(pattern.lower())).match
    for current, _, names in os.walk(base, onerror=lambda e: unreadable.append(str(e.filename))):
        if time.monotonic() > deadline:
            raise ToolError(f"Listing {folder} takes too long: choose a smaller folder.")
        # The path asked for, not the resolved one: it has to match the paths known to the services
        shown = Path(folder) / Path(current).relative_to(base)
        for name in names:
            if not match(name.lower()):
                continue
            try:
                st = os.lstat(os.path.join(current, name))
            except OSError:
                continue
            if len(rows) >= MAX_FILES:
                raise ToolError(f"More than {MAX_FILES} files in {folder}: choose a smaller folder or a narrower pattern.")
            modified = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime))
            rows.append(dict(zip(FILE_COLUMNS, (str(shown), name, str(shown / name), Path(name).suffix.lower().lstrip("."),
                                                st.st_size, modified, st.st_nlink), strict=True)))
    return rows, [f"{len(unreadable)} folders could not be read, e.g. {unreadable[0]}"] if unreadable else []


async def _load(name: str, table: Table) -> tuple[list[dict], list[str]]:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) or name.lower().startswith("sqlite"):
        raise ToolError(f"Invalid table name: {name}")
    if table.folder and not (table.instance or table.path):
        return await asyncio.to_thread(_files, table.folder, table.pattern)
    if table.folder or not (table.instance and table.path):
        raise ToolError(f"Table {name}: give either instance and path, or folder.")
    data = await state.s().read(table.instance, table.path, table.params)
    rows = _find_rows(data, table.rows)
    total = _total(data)
    notes = [f"INCOMPLETE: {len(rows)} rows out of {total}, ask for a larger page in params"] if total and total > len(rows) else []
    out = [_flatten(_clean(r)) for r in rows]
    if state.s().clients[table.instance].cfg.type == "plex":
        for flat, row in zip(out, rows, strict=True):
            if folder := _plex_folder(row):
                flat["folder"] = folder
    return out, notes


def _plex_folder(row: Any) -> str | None:
    """Folder of the first video file, comparable by equality with the folders of the files on disk."""
    try:
        return str(PurePosixPath(row["Media"][0]["Part"][0]["file"]).parent)
    except (KeyError, IndexError, TypeError):
        return None


def _run(tables: dict[str, list[dict]], sql: str | None, limit: int, notes: dict[str, list[str]]) -> dict:
    db = sqlite3.connect(":memory:")
    try:
        columns: dict[str, list[str]] = {}
        for name, rows in tables.items():
            seen: dict[str, str] = {}  # SQLite ignores the case of column names
            for row in rows:
                for key in row:
                    if len(seen) < MAX_COLUMNS:
                        seen.setdefault(key.lower(), key)
            columns[name] = list(seen.values()) or ["value"]
            db.execute(f'CREATE TABLE "{name}" ({", ".join(f"{chr(34)}{c}{chr(34)}" for c in columns[name])})')
            db.executemany(f'INSERT INTO "{name}" VALUES ({", ".join("?" * len(columns[name]))})',
                           ([row.get(c) for c in columns[name]] for row in rows))
        if not sql:
            def example(rows: list[dict]) -> dict[str, str]:
                """The first real value of each column: the first row alone often has empty ones."""
                found: dict[str, str] = {}
                for row in rows[:5000]:
                    for k, v in row.items():
                        if k not in found and v not in (None, "", "[]"):
                            found[k] = str(v)[:80]
                return found

            return {"tables": {name: {"rows": len(rows), "columns": columns[name], "example": example(rows)}
                               for name, rows in tables.items()}}
        db.commit()
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE)
        db.set_authorizer(lambda action, *_: sqlite3.SQLITE_OK if action in ALLOWED else sqlite3.SQLITE_DENY)
        deadline = time.monotonic() + SQL_SECONDS
        db.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        try:
            cursor = db.execute(sql)
            found = cursor.fetchmany(bulk.MAX_ROWS + 1)
        except (sqlite3.Error, sqlite3.Warning, OverflowError) as e:
            if "interrupted" in str(e):
                raise ToolError(f"The query takes more than {SQL_SECONDS} s: simplify it (join on equality, not on LIKE).") from e
            if "not authorized" in str(e):
                raise ToolError("Only SELECT is possible.") from e
            raise ToolError(f"SQL error: {e}. Columns: {json.dumps(columns, ensure_ascii=False)[:6000]}") from e
        names = [d[0] for d in cursor.description or []]
        share = f"{len(found)} rows; " + ", ".join(f"{name} has {len(rows)}" for name, rows in tables.items())
        whole = any(len(rows) == len(found) > 1 for rows in tables.values())
        selection = bulk.remember(names, found, share, "; ".join(
            (["the WHOLE list is selected"] if whole else []) + [n for ns in notes.values() for n in ns]))
        # First, because clients may cut long or old results
        out: dict[str, Any] = {"selection": selection} if selection else {}
        out |= {"total": len(found) if len(found) <= bulk.MAX_ROWS else f"more than {bulk.MAX_ROWS}", "columns": names, "rows": [
            [v if isinstance(v, (int, float, type(None))) else (v if isinstance(v, str) else repr(v))[:2000] for v in row]
            for row in found[:limit]]}
        if len(found) > limit:
            out["truncated"] = f"only the first {limit} rows are shown"
        return out | {"table_rows": {name: len(rows) for name, rows in tables.items()}}
    finally:
        db.close()


def register(mcp: MCPServer) -> None:
    @tool(mcp)
    async def stack_query(tables: dict[str, Table], sql: str | None = None, limit: int = 100) -> dict:
        """Run ONE read-only SQL query (SQLite) over whole lists. THE tool to count, compare, group, sort or cross-check many
        items ("how many movies have no...", "which series..."): never go through a library item by item. Each table is filled
        from an API route or from the files of a folder, then `sql` is a SELECT over them; joins between services are possible.
        Without `sql`: returns the columns and an example of each table; do that first when unsure of the names.
        Nested objects become columns joined by _ (movieFile_mediaInfo_audioLanguages); lists are JSON text (json_each);
        booleans are 0/1. Columns of a file table: folder, name, path, extension, size, modified, links.
        Audio and subtitle languages are three-letter codes with variants: French is fre OR fra, German ger/deu, Dutch dut/nld,
        Chinese chi/zho... Test all variants, and coalesce(column, '') since NULL never matches. When filtering on the values
        of a column, look at its distinct values first instead of guessing them.
        Useful routes: Radarr /movie (path = movie folder, hasFile), Sonarr /series, Plex /library/sections/ID/all (folder = folder
        of the video, the same as for files).
        `total` counts all the rows found, `limit` only what is displayed. `selection` is the id of this exact list: to act on
        all of it at once, give it to bulk_run.
        Example, movies without a poster file in their folder:
        tables={"m": {"instance": "radarr", "path": "/movie"}, "f": {"folder": "/movies", "pattern": "*poster.*"}}
        sql="SELECT count(*) FROM m WHERE hasFile AND path NOT IN (SELECT folder FROM f)"
        Check table_rows and notes before you conclude: an empty table or paths that never match mean a wrong source."""
        if not tables or len(tables) > 6:
            raise ToolError("Give 1 to 6 tables.")
        loaded = await asyncio.gather(*(_load(name, table) for name, table in tables.items()))
        rows = {name: r for name, (r, _) in zip(tables, loaded, strict=True)}
        notes = {name: n for name, (_, n) in zip(tables, loaded, strict=True) if n}
        out = await asyncio.to_thread(_run, rows, sql, max(1, min(limit, 500)), notes)
        return out | ({"notes": notes} if notes else {})
