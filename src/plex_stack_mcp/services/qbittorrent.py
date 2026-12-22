"""qBittorrent (Web API v2, compatible with 4.x and 5.x)."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from ..client import ServiceClient, confirm_or_preview, pick, require_write, tool
from ..state import state

TORRENT_KEYS = ["hash", "name", "state", "progress", "size", "dlspeed", "upspeed", "eta", "ratio",
                "category", "tags", "save_path", "num_seeds", "num_leechs", "added_on", "completion_on"]


def _some(hashes: list[str]) -> str:
    if not hashes or "all" in hashes:
        raise ToolError("Give the hashes of the torrents (see qbit_list).")
    return "|".join(hashes)


def _hashes(hashes: list[str]) -> str:
    return "|".join(hashes) if hashes else "all"


async def _post_v5_fallback(c: ServiceClient, v4: str, v5: str, data: dict) -> Any:
    """qBittorrent 5 renamed pause/resume to stop/start."""
    try:
        return await c.post(v5, data=data)
    except ToolError as e:
        if "HTTP 404" not in str(e):
            raise
        return await c.post(v4, data=data)


def register(mcp: MCPServer) -> None:
    @tool(mcp)
    async def qbit_list(
        instance: str | None = None,
        filter: Literal["all", "downloading", "seeding", "completed", "paused", "stopped", "active",
                        "inactive", "stalled", "stalled_uploading", "stalled_downloading", "errored"] = "all",
        category: str | None = None,
        tag: str | None = None,
        search: str | None = None,
        sort: str = "added_on",
        limit: int = 50,
    ) -> list:
        """List torrents (state filter, category, tag, text)."""
        c = state.s().get("qbittorrent", instance)
        rows = await c.get("/torrents/info", params={"filter": filter, "category": category, "tag": tag,
                                                     "sort": sort, "reverse": "true"})
        if search:
            rows = [r for r in rows if search.lower() in r.get("name", "").lower()]
        out = []
        for r in rows[:limit]:
            row = pick(r, TORRENT_KEYS)
            row["progress"] = round((r.get("progress") or 0) * 100, 1)
            row["ratio"] = round(r.get("ratio") or 0, 2)
            out.append(row)
        return out

    @tool(mcp)
    async def qbit_torrent_details(torrent_hash: str, instance: str | None = None) -> dict:
        """Properties, files and trackers of a torrent."""
        c = state.s().get("qbittorrent", instance)
        props = await c.get("/torrents/properties", params={"hash": torrent_hash})
        files = await c.get("/torrents/files", params={"hash": torrent_hash})
        trackers = await c.get("/torrents/trackers", params={"hash": torrent_hash})
        return {
            "properties": props,
            "files": [pick(f, ["index", "name", "size", "progress", "priority"]) for f in files],
            "trackers": [pick(t, ["url", "status", "msg", "num_seeds", "num_peers"]) for t in trackers
                         if not str(t.get("url", "")).startswith("** [")],
        }

    @tool(mcp)
    async def qbit_add(
        urls: list[str],
        instance: str | None = None,
        category: str | None = None,
        save_path: str | None = None,
        tags: list[str] | None = None,
        paused: bool = False,
    ) -> Any:
        """Add torrents by magnet link or .torrent URL."""
        c = state.s().get("qbittorrent", instance)
        require_write(c)
        data = {"urls": "\n".join(urls), "category": category, "savepath": save_path,
                "tags": ",".join(tags) if tags else None,
                "paused": str(paused).lower(), "stopped": str(paused).lower()}
        data = {k: v for k, v in data.items() if v is not None}
        return await c.post("/torrents/add", files={k: (None, v) for k, v in data.items()})

    @tool(mcp)
    async def qbit_action(
        action: Literal["pause", "resume", "recheck", "reannounce", "top_priority", "bottom_priority",
                        "force_start_on", "force_start_off"],
        hashes: list[str],
        instance: str | None = None,
    ) -> Any:
        """Action on torrents (empty list = all): pause, resume, recheck, reannounce, priority, force start."""
        c = state.s().get("qbittorrent", instance)
        require_write(c)
        data = {"hashes": _hashes(hashes)}
        if action == "pause":
            return await _post_v5_fallback(c, "/torrents/pause", "/torrents/stop", data)
        if action == "resume":
            return await _post_v5_fallback(c, "/torrents/resume", "/torrents/start", data)
        if action.startswith("force_start"):
            return await c.post("/torrents/setForceStart", data={**data, "value": str(action.endswith("on")).lower()})
        path = {"recheck": "/torrents/recheck", "reannounce": "/torrents/reannounce",
                "top_priority": "/torrents/topPrio", "bottom_priority": "/torrents/bottomPrio"}[action]
        return await c.post(path, data=data)

    @tool(mcp)
    async def qbit_delete(hashes: list[str], instance: str | None = None, delete_files: bool = False,
                          confirm: bool = False) -> Any:
        """Delete torrents (delete_files=true also erases the data). DESTRUCTIVE: confirm=true required."""
        c = state.s().get("qbittorrent", instance)
        require_write(c)
        if not hashes:
            raise ToolError("Provide at least one hash (deleting 'all' is not allowed here).")
        if not confirm:
            info = await c.get("/torrents/info", params={"hashes": _hashes(hashes)})
            return confirm_or_preview(False, "qbit_delete", {
                "delete_files": delete_files, "torrents": [pick(t, ["hash", "name", "size", "category"]) for t in info]})
        return await c.post("/torrents/delete", data={"hashes": _hashes(hashes),
                                                      "deleteFiles": str(delete_files).lower()})

    @tool(mcp)
    async def qbit_categories(instance: str | None = None) -> Any:
        """Existing categories (with save path) and tags."""
        c = state.s().get("qbittorrent", instance)
        return {"categories": await c.get("/torrents/categories"), "tags": await c.get("/torrents/tags")}

    @tool(mcp)
    async def qbit_set_category(hashes: list[str], category: str, instance: str | None = None) -> Any:
        """Change the category of torrents ('' to remove)."""
        c = state.s().get("qbittorrent", instance)
        require_write(c)
        return await c.post("/torrents/setCategory", data={"hashes": _some(hashes), "category": category})

    @tool(mcp)
    async def qbit_tags(hashes: list[str], tags: list[str], mode: Literal["add", "remove"] = "add",
                        instance: str | None = None) -> Any:
        """Add or remove tags on torrents."""
        c = state.s().get("qbittorrent", instance)
        require_write(c)
        path = "/torrents/addTags" if mode == "add" else "/torrents/removeTags"
        return await c.post(path, data={"hashes": _some(hashes), "tags": ",".join(tags)})

    @tool(mcp)
    async def qbit_transfer(instance: str | None = None) -> dict:
        """Global speeds, limits, alternative speed mode, version."""
        c = state.s().get("qbittorrent", instance)
        info = await c.get("/transfer/info")
        mode = await c.get("/transfer/speedLimitsMode")
        version = await c.get("/app/version")
        return {"version": version.get("text") if isinstance(version, dict) else version,
                "alt_speed_enabled": str(mode.get("text") if isinstance(mode, dict) else mode).strip() == "1",
                **(info if isinstance(info, dict) else {})}

    @tool(mcp)
    async def qbit_set_limits(
        instance: str | None = None,
        download_limit_kib: int | None = None,
        upload_limit_kib: int | None = None,
        alt_speed: bool | None = None,
    ) -> dict:
        """Set the global limits (KiB/s, 0 = unlimited) and/or enable/disable alternative speed."""
        c = state.s().get("qbittorrent", instance)
        require_write(c)
        if download_limit_kib is not None:
            await c.post("/transfer/setDownloadLimit", data={"limit": download_limit_kib * 1024})
        if upload_limit_kib is not None:
            await c.post("/transfer/setUploadLimit", data={"limit": upload_limit_kib * 1024})
        if alt_speed is not None:
            mode = await c.get("/transfer/speedLimitsMode")
            current = str(mode.get("text") if isinstance(mode, dict) else mode).strip() == "1"
            if current != alt_speed:
                await c.post("/transfer/toggleSpeedLimitsMode")
        return await qbit_transfer(instance)
