"""Run an existing tool on every row of a frozen selection, with one confirmation, in the background."""

from __future__ import annotations

import asyncio
import json
import random
import secrets
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from ..client import require_write, tool
from ..state import state

MAX_ROWS = 10_000
MAX_CHARS = 5_000_000
KEEP_SELECTIONS = 30
KEEP_JOBS = 20
TTL = 24 * 3600
PLAN_TTL = 30 * 60
MAX_RUNNING = 3
MAX_FAILURES_IN_A_ROW = 10
FIRST_WAIT = 40  # seconds, well below the timeout of the clients
NEXT_WAIT = 45
COMMAND_SECONDS = 1800


@dataclass(frozen=True)
class Bulk:
    """How a tool may be run in bulk. A tool that is not listed below cannot be."""

    service: str
    item: str                                  # the parameter that tells what each row acts on
    chunk: int = 1                             # above 1, `item` is a list: that many rows per call
    parallel: int = 1
    limit: int = MAX_ROWS
    forced: dict[str, Any] = field(default_factory=dict)  # cannot be changed by the caller
    wait: bool = False                         # the tool starts a command of the service: wait for its end
    replaces: str | None = None                # what is lost, for the confirmation


POSTER = "the current Plex poster of each item (locked afterwards), and the poster.jpg of the movie folder if the server saves them"
TOOLS = {
    # Always locked: otherwise Plex could replace hundreds of posters at its next refresh
    "plex_upload_artwork_file": Bulk("plex", "rating_key", parallel=2, forced={"lock": True, "confirm": True}, replaces=POSTER),
    "plex_set_artwork_from_url": Bulk("plex", "rating_key", parallel=2, forced={"lock": True, "confirm": True}, replaces=POSTER),
    "plex_save_poster": Bulk("plex", "rating_key", parallel=2, replaces="the poster.jpg of each movie folder"),
    "plex_lock_artwork": Bulk("plex", "rating_key", parallel=2),
    "plex_refresh_item": Bulk("plex", "rating_key", parallel=2),
    "radarr_search": Bulk("radarr", "movie_ids", chunk=10, limit=500, wait=True),
}


@dataclass
class Selection:
    rows: list[dict[str, Any]]
    share: str = ""
    warning: str = ""
    created: float = field(default_factory=time.monotonic)


@dataclass
class Call:
    args: dict[str, Any]
    rows: list[dict[str, Any]]


@dataclass
class Job:
    id: str
    tool: str
    total: int
    status: str = "running"
    done: int = 0
    outcomes: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    reasons: Counter = field(default_factory=Counter)
    task: asyncio.Task | None = None
    selections: dict[str, str] = field(default_factory=dict)


@dataclass
class Plan:
    calls: list[Call]
    created: float = field(default_factory=time.monotonic)
    job: Job | None = None


selections: dict[str, Selection] = {}
plans: dict[str, Plan] = {}
jobs: dict[str, Job] = {}


def remember(columns: list[str], rows: list, share: str = "", warning: str = "") -> str | None:
    """Freeze these rows and return the id of the selection; None if they are too many. Ids are random, so that an old one
    never means another list."""
    if not rows or len(rows) > MAX_ROWS:
        return None
    kept = [dict(zip(columns, row, strict=True)) for row in rows]
    size = 0
    for row in kept:
        size += sum(len(v) if isinstance(v, str) else 8 for v in row.values())
        if size > MAX_CHARS:
            return None
    return _store(Selection(kept, share, warning))


def _store(selection: Selection) -> str:
    for old in [k for k, s in selections.items() if time.monotonic() - s.created > TTL]:
        del selections[old]
    while len(selections) >= KEEP_SELECTIONS:
        del selections[next(iter(selections))]
    key = f"sel_{secrets.token_hex(4)}"
    selections[key] = selection
    return key


def _name(row: dict[str, Any], item: str) -> str:
    return str(row.get("label") or row.get(item))[:120]


async def _schema(mcp: MCPServer, name: str) -> dict[str, Any]:
    return next(t.input_schema for t in await mcp.list_tools() if t.name == name)


def _convert(name: str, value: Any, schema: dict[str, Any]) -> Any:
    """SQL has neither booleans nor lists, and Plex ids can be numbers or text."""
    types = {schema.get("type"), *(s.get("type") for s in schema.get("anyOf", []))}
    if value is None and "null" not in types:
        raise ToolError(f"Column {name} has empty values: exclude them in the query.")
    if "boolean" in types and value in (0, 1):
        return bool(value)
    if types & {"array", "object"} and isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError as e:
            raise ToolError(f"Column {name}: not valid JSON.") from e
    if "string" in types and isinstance(value, int) and "integer" not in types:
        return str(value)
    if types == {"integer"} and not isinstance(value, int):
        raise ToolError(f"Column {name}: a whole number is expected, not {value!r}.")
    return value


async def _plan(mcp: MCPServer, selection: Selection, name: str, args: dict[str, Any]) -> list[Call]:
    policy = TOOLS[name]
    params = (await _schema(mcp, name))["properties"]
    columns = [c for c in selection.rows[0] if c != "label"]
    usable = ", ".join(p for p in params if p not in policy.forced)
    if unknown := [c for c in [*columns, *args] if c not in params]:
        raise ToolError(f"{name} has no parameter {', '.join(unknown)}. Name the columns of the query like its parameters "
                        f"({usable}), plus label.")
    if both := [c for c in columns if c in args]:
        raise ToolError(f"Given both as a column and in args: {', '.join(both)}.")
    for key, value in policy.forced.items():
        if key in columns or args.get(key, value) != value:
            raise ToolError(f"{key} is always {json.dumps(value)} in bulk.")
    if policy.item not in columns:
        raise ToolError(f"The selection needs a column {policy.item}.")
    if len(selection.rows) > policy.limit:
        raise ToolError(f"{len(selection.rows)} items, but {name} accepts {policy.limit} at once: narrow the query (LIMIT).")
    require_write(state.s().get(policy.service, args.get("instance") or selection.rows[0].get("instance")))

    seen: dict[Any, dict] = {}
    for row in selection.rows:
        is_list = policy.chunk > 1
        values = {c: _convert(c, row[c], params[c].get("items", {"type": "integer"}) if is_list and c == policy.item else params[c])
                  for c in columns}
        before = seen.setdefault(values[policy.item], {"values": values, "row": row})
        if before["values"] != values:
            raise ToolError(f"Two different values for the same item: {_name(row, policy.item)}. Keep one row per item.")
    fixed = {**args, **policy.forced}
    if policy.chunk == 1:
        return [Call({**fixed, **s["values"]}, [s["row"]]) for s in seen.values()]
    groups: dict[str, list[dict]] = {}
    for s in seen.values():
        others = {k: v for k, v in s["values"].items() if k != policy.item}
        groups.setdefault(json.dumps(others, sort_keys=True, default=str), []).append(s)
    return [Call({**fixed, **part[0]["values"], policy.item: [s["values"][policy.item] for s in part]}, [s["row"] for s in part])
            for group in groups.values() for part in (group[i:i + policy.chunk] for i in range(0, len(group), policy.chunk))]


def _preview(name: str, args: dict[str, Any], selection: Selection, calls: list[Call]) -> dict[str, Any]:
    policy = TOOLS[name]
    names = [_name(r, policy.item) for c in calls for r in c.rows]
    shown = names[:5] + random.sample(names[5:], min(5, len(names) - 5)) if len(names) > 5 else names
    details: dict[str, Any] = {"names": f"{len(names)} items: {', '.join(shown)}{', …' if len(names) > len(shown) else ''}",
                               "tool": name, "args": args | {k: v for k, v in policy.forced.items() if k != "confirm"}}
    if policy.replaces:
        details["replaces"] = policy.replaces
    if missing := [_name(c.rows[0], policy.item) for c in calls if "file_path" in c.args and not Path(c.args["file_path"]).is_file()]:
        details["problem"] = f"{len(missing)} files not found, they will fail: {', '.join(missing[:5])}"
    if selection.share:
        details["share"] = selection.share
    if selection.warning:
        details["service_warning"] = selection.warning
    details["every_item"] = names[:200]
    return {"dry_run": True, "action": f"bulk {name}", "details": details,
            "message": "Nothing was done. Re-run with the same arguments and confirm=true after the user has approved."}


async def _command_done(service: str, instance: str | None, result: Any) -> None:
    command = result.get("id") if isinstance(result, dict) else None
    if command is None:
        return
    client = state.s().get(service, instance)
    deadline = time.monotonic() + COMMAND_SECONDS
    while time.monotonic() < deadline:
        status = (await client.get(f"/command/{command}")).get("status")
        if status == "completed":
            return
        if status in ("failed", "aborted", "cancelled", "orphaned"):
            raise ToolError(f"command {status}")
        await asyncio.sleep(3)
    raise ToolError("the command is still running after 30 minutes")


async def _run_call(mcp: MCPServer, name: str, call: Call) -> str:
    """Name of the outcome."""
    policy = TOOLS[name]
    res = await mcp.call_tool(name, call.args)
    result = json.loads(res.content[0].text)
    if policy.wait:
        await _command_done(policy.service, call.args.get("instance"), result)
    if isinstance(result, dict) and result.get("lock_verified") is False:
        return "applied_but_not_locked"
    if name == "plex_save_poster" and "not saved" in str(result.get("file")).lower():
        raise ToolError(str(result["file"]))
    return "ok"


async def _work(mcp: MCPServer, job: Job, calls: list[Call]) -> None:
    todo = iter(calls)
    in_a_row = 0
    started: set[int] = set()

    async def worker() -> None:
        nonlocal in_a_row
        for call in todo:
            if job.status != "running":
                return
            started.add(id(call))
            try:
                outcome = await _run_call(mcp, job.tool, call)
                in_a_row = 0
            except Exception as e:  # one bad item must not stop the others
                outcome = "failed"
                job.reasons[str(e).removeprefix(f"Error executing tool {job.tool}: ")[:200]] += len(call.rows)
                in_a_row += 1
            job.outcomes.setdefault(outcome, []).extend(call.rows)
            job.done += len(call.rows)
            if in_a_row >= MAX_FAILURES_IN_A_ROW and job.status == "running":
                job.status = "stopped: too many failures in a row"

    await asyncio.gather(*(worker() for _ in range(TOOLS[job.tool].parallel)))
    if job.status == "running":
        job.status = "finished"
    elif left := [r for c in calls if id(c) not in started for r in c.rows]:
        job.outcomes["not_done"] = left


def _report(job: Job) -> dict[str, Any]:
    out: dict[str, Any] = {"job_id": job.id, "status": job.status, "tool": job.tool, "done": job.done, "total": job.total}
    if job.task and not job.task.done():
        return out | {"failed_so_far": len(job.outcomes.get("failed", []))}
    outcomes: dict[str, Any] = {}
    for outcome, rows in job.outcomes.items():
        outcomes[outcome] = {"count": len(rows)}
        if outcome != "ok":
            if job.selections.get(outcome) not in selections:
                job.selections[outcome] = _store(Selection(rows))
            outcomes[outcome] |= {"names": [_name(r, TOOLS[job.tool].item) for r in rows[:50]], "selection": job.selections[outcome]}
    if job.reasons:
        outcomes["failed"]["reasons"] = dict(job.reasons.most_common(10))
    return out | {"outcomes": outcomes}


async def _wait(job: Job, seconds: float) -> dict[str, Any]:
    if job.task:
        await asyncio.wait({job.task}, timeout=seconds)
    return _report(job)


def register(mcp: MCPServer) -> None:
    async def bulk_run(selection: str, tool: str, args: dict[str, Any] | None = None, confirm: bool = False) -> dict:
        name, fixed = tool, args or {}
        if name not in TOOLS:
            raise ToolError(f"{name} cannot be run in bulk. Possible tools: {', '.join(TOOLS)}.")
        key = json.dumps([selection, name, fixed], sort_keys=True, default=str)
        for old in [k for k, p in plans.items() if time.monotonic() - p.created > (TTL if p.job else PLAN_TTL)]:
            del plans[old]
        plan = plans.get(key)
        if confirm:
            if plan is None:
                raise ToolError("Nothing was done: call it without confirm first (a preview is valid for 30 minutes).")
            if plan.job is None:  # otherwise a repeated confirmation: same job
                if sum(j.status == "running" for j in jobs.values()) >= MAX_RUNNING:
                    raise ToolError(f"{MAX_RUNNING} bulk jobs are already running: wait for one to end (bulk_job).")
                job = Job(f"job_{secrets.token_hex(4)}", name, sum(len(c.rows) for c in plan.calls))
                while len(jobs) >= KEEP_JOBS:
                    del jobs[next(k for k, j in jobs.items() if j.status != "running")]
                jobs[job.id] = plan.job = job
                job.task = asyncio.create_task(_work(mcp, job, plan.calls))
            return await _wait(plan.job, FIRST_WAIT)
        chosen = selections.get(selection)
        if chosen is None:
            raise ToolError(f"Unknown or expired selection {selection}: run the query again.")
        if plan is None or plan.job:  # asked again after a run: a new plan, to be confirmed again
            plan = plans[key] = Plan(await _plan(mcp, chosen, name, fixed))
        return _preview(name, fixed, chosen, plan.calls)

    bulk_run.__doc__ = f"""Run one tool on EVERY row of a selection, with a single confirmation, in the background. Use it beyond
        about 10 items instead of calling a tool again and again.
        1. Get a selection from stack_query, and look at its total and first rows: exactly these rows will be processed. Its
        columns must be named like the parameters of the tool (AS), plus label: what the user will read, e.g. title and year.
        2. bulk_run(selection, tool, args), where args = the parameters that are the same for every row.
        Example: every poster.jpg on disk becomes the locked Plex poster of its movie. tables={{"p": {{"instance": "plex", "path":
        "/library/sections/1/all"}}, "f": {{"folder": "/movies", "pattern": "poster.jpg"}}}}, sql="SELECT p.ratingKey AS rating_key,
        f.path AS file_path, p.title || ' (' || p.year || ')' AS label FROM p JOIN f ON f.folder = p.folder",
        then tool="plex_upload_artwork_file". Posters set in bulk are always locked.
        A short job returns its result, a long one is followed with bulk_job. Failed items come back as a new selection.
        Possible tools: {", ".join(TOOLS)}."""
    tool(mcp)(bulk_run)

    @tool(mcp)
    async def bulk_job(job_id: str | None = None, cancel: bool = False) -> Any:
        """Progress or result of a bulk_run (waits up to 45 s while it is running, so do not call it in a loop). Without job_id:
        the recent ones. cancel=true stops it after the current items: what is already done stays done."""
        if job_id is None:
            return [{"job_id": j.id, "status": j.status, "tool": j.tool, "done": j.done, "total": j.total} for j in jobs.values()]
        job = jobs.get(job_id)
        if job is None:
            raise ToolError(f"Unknown job {job_id}: the server may have restarted, which stops the jobs. Check what was done.")
        if cancel and job.status == "running":
            job.status = "cancelled"
        return await _wait(job, NEXT_WAIT)
