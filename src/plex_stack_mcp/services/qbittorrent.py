"""qBittorrent (API Web v2, compatible 4.x et 5.x)."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from ..client import ServiceClient, confirm_or_preview, pick, require_write, tool
from ..state import state

TORRENT_KEYS = ["hash", "name", "state", "progress", "size", "dlspeed", "upspeed", "eta", "ratio",
                "category", "tags", "save_path", "num_seeds", "num_leechs", "added_on", "completion_on"]


def _hashes(hashes: list[str]) -> str:
    return "|".join(hashes) if hashes else "all"


async def _post_v5_fallback(c: ServiceClient, v4: str, v5: str, data: dict) -> Any:
    """qBittorrent 5 a renommé pause/resume en stop/start."""
    try:
        return await c.post(v5, data=data)
    except ToolError as e:
        if "HTTP 404" not in str(e):
            raise
        return await c.post(v4, data=data)


def register(mcp: FastMCP) -> None:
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
        """Liste les torrents (filtre d'état, catégorie, tag, texte)."""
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
        """Propriétés, fichiers et trackers d'un torrent."""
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
        """Ajoute des torrents par lien magnet ou URL .torrent."""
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
        """Action sur des torrents (liste vide = tous) : pause, reprise, revérification, réannonce, priorité, démarrage forcé."""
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
        """Supprime des torrents (delete_files=true efface aussi les données). DESTRUCTIF : confirm=true requis."""
        c = state.s().get("qbittorrent", instance)
        require_write(c)
        if not hashes:
            raise ToolError("Donne au moins un hash (la suppression de 'tous' n'est pas autorisée ici).")
        if not confirm:
            info = await c.get("/torrents/info", params={"hashes": _hashes(hashes)})
            return confirm_or_preview(False, "qbit_delete", {
                "delete_files": delete_files, "torrents": [pick(t, ["hash", "name", "size", "category"]) for t in info]})
        return await c.post("/torrents/delete", data={"hashes": _hashes(hashes),
                                                      "deleteFiles": str(delete_files).lower()})

    @tool(mcp)
    async def qbit_categories(instance: str | None = None) -> Any:
        """Catégories (avec chemin d'enregistrement) et tags existants."""
        c = state.s().get("qbittorrent", instance)
        return {"categories": await c.get("/torrents/categories"), "tags": await c.get("/torrents/tags")}

    @tool(mcp)
    async def qbit_set_category(hashes: list[str], category: str, instance: str | None = None) -> Any:
        """Change la catégorie de torrents ('' pour retirer)."""
        c = state.s().get("qbittorrent", instance)
        require_write(c)
        return await c.post("/torrents/setCategory", data={"hashes": _hashes(hashes), "category": category})

    @tool(mcp)
    async def qbit_tags(hashes: list[str], tags: list[str], mode: Literal["add", "remove"] = "add",
                        instance: str | None = None) -> Any:
        """Ajoute ou retire des tags sur des torrents."""
        c = state.s().get("qbittorrent", instance)
        require_write(c)
        path = "/torrents/addTags" if mode == "add" else "/torrents/removeTags"
        return await c.post(path, data={"hashes": _hashes(hashes), "tags": ",".join(tags)})

    @tool(mcp)
    async def qbit_transfer(instance: str | None = None) -> dict:
        """Vitesses globales, limites, mode vitesse alternative, version."""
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
        """Règle les limites globales (Kio/s, 0 = illimité) et/ou active/désactive la vitesse alternative."""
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
