"""Containers of one Docker Compose project: status, logs, restart (through a filtering socket proxy)."""

from __future__ import annotations

import json
import re
import socket
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from ..client import ServiceClient, confirm_or_preview, require_write, tool
from ..state import state

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


async def _containers(c: ServiceClient) -> list[dict]:
    """Only the project's containers: nothing else on the host is visible to the tools."""
    filters = json.dumps({"label": [f"com.docker.compose.project={c.cfg.project}"]})
    return await c.get("/containers/json", params={"all": 1, "filters": filters})


def _service(row: dict) -> str:
    return row["Labels"].get("com.docker.compose.service", "")


async def _find(c: ServiceClient, service: str) -> tuple[dict, list[dict]]:
    rows = await _containers(c)
    for row in rows:
        if _service(row) == service:
            return row, rows
    raise ToolError(f"Unknown service '{service}'. Available: {sorted(map(_service, rows))}")


def _decode_logs(data: bytes) -> str:
    """Docker prefixes each chunk with 8 bytes (stream, 0, 0, 0, size), except for TTY containers."""
    out, i = [], 0
    while i + 8 <= len(data) and data[i] <= 2 and data[i + 1:i + 4] == b"\0\0\0":
        size = int.from_bytes(data[i + 4:i + 8], "big")
        out.append(data[i + 8:i + 8 + size])
        i += 8 + size
    out.append(data[i:])
    return _ANSI.sub("", b"".join(out).decode("utf-8", "replace"))


def register(mcp: MCPServer) -> None:
    @tool(mcp)
    async def docker_containers(instance: str | None = None) -> list:
        """List the stack's containers: service, state, uptime and health."""
        c = state.s().get("docker", instance)
        return sorted(({"service": _service(r), "state": r.get("State"), "status": r.get("Status"),
                        "image": r.get("Image")} for r in await _containers(c)), key=lambda r: r["service"])

    @tool(mcp)
    async def docker_logs(service: str, lines: int = 100, search: str | None = None,
                          instance: str | None = None) -> dict:
        """Last log lines of a service (1000 at most); `search` keeps only the lines containing that text."""
        c = state.s().get("docker", instance)
        row, _ = await _find(c, service)
        r = await c.get(f"/containers/{row['Id']}/logs", raw=True,
                        params={"stdout": 1, "stderr": 1, "timestamps": 1, "tail": max(1, min(lines, 1000))})
        found = _decode_logs(r.content).splitlines()
        if search:
            found = [line for line in found if search.lower() in line.lower()]
        return {"service": service, "status": row.get("Status"), "lines": [line[:1000] for line in found]}

    @tool(mcp)
    async def docker_restart(service: str, instance: str | None = None, confirm: bool = False) -> Any:
        """Restart a service of the stack, and the ones sharing its network (e.g. behind a VPN container).
        Interrupts the service: confirm=true required."""
        c = state.s().get("docker", instance)
        require_write(c)
        row, rows = await _find(c, service)
        if row["Id"].startswith(socket.gethostname()):
            raise ToolError("This is the MCP server itself: restarting it would cut this conversation's connection.")
        # these lose their network when the container that owns it restarts
        linked = [r for r in rows if (r.get("HostConfig") or {}).get("NetworkMode") == f"container:{row['Id']}"
                  and r.get("State") == "running"]
        targets = [row, *linked]
        names = [_service(r) for r in targets]
        if p := confirm_or_preview(confirm, "docker_restart", {"services": names}):
            return p
        for r in targets:
            await c.post(f"/containers/{r['Id']}/restart", params={"t": 15})
        return {"ok": True, "restarted": names}
