"""Prowlarr: indexers, search, synchronization to the *arr apps."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.mcpserver import MCPServer

from ..client import pick, require_write, tool
from ..state import state


def register(mcp: MCPServer) -> None:
    @tool(mcp)
    async def prowlarr_indexers(instance: str | None = None) -> list:
        """List the Prowlarr indexers with their status (enabled, failing until…)."""
        c = state.s().get("prowlarr", instance)
        idx = await c.get("/indexer")
        status = {s.get("indexerId"): s for s in await c.get("/indexerstatus")}
        out = []
        for i in idx:
            row = pick(i, ["id", "name", "enable", "protocol", "privacy", "priority", "appProfileId", "tags"])
            st = status.get(i["id"])
            if st:
                row["disabledTill"] = st.get("disabledTill")
                row["mostRecentFailure"] = st.get("mostRecentFailure")
            out.append(row)
        return out

    @tool(mcp)
    async def prowlarr_test_indexers(instance: str | None = None) -> Any:
        """Test all indexers and return the ones in error."""
        c = state.s().get("prowlarr", instance)
        res = await c.post("/indexer/testall")
        if isinstance(res, list):
            return [r for r in res if not r.get("isValid")] or {"all_valid": True, "count": len(res)}
        return res

    @tool(mcp)
    async def prowlarr_set_indexer_enabled(indexer_id: int, enabled: bool, instance: str | None = None) -> dict:
        """Enable or disable an indexer."""
        c = state.s().get("prowlarr", instance)
        require_write(c)
        i = await c.get(f"/indexer/{indexer_id}")
        i["enable"] = enabled
        res = await c.put(f"/indexer/{indexer_id}", json=i)
        return pick(res, ["id", "name", "enable"])

    @tool(mcp)
    async def prowlarr_search(
        query: str,
        instance: str | None = None,
        search_type: Literal["search", "tvsearch", "movie"] = "search",
        indexer_ids: list[int] | None = None,
        categories: list[int] | None = None,
        limit: int = 30,
    ) -> list:
        """Search the indexers through Prowlarr (Newznab categories: 2000 movies, 5000 TV, 5070 anime…)."""
        c = state.s().get("prowlarr", instance)
        params: list[tuple[str, Any]] = [("query", query), ("type", search_type), ("limit", limit)]
        params += [("indexerIds", i) for i in indexer_ids or []]
        params += [("categories", cat) for cat in categories or []]
        rows = await c.get("/search", params=params)
        rows.sort(key=lambda x: -(x.get("seeders") or 0))
        out = []
        for x in rows[:limit]:
            row = pick(x, ["guid", "indexerId", "indexer", "title", "size", "seeders", "leechers",
                           "publishDate", "protocol"])
            row["categories"] = [cat.get("name") for cat in x.get("categories") or []]
            out.append(row)
        return out

    @tool(mcp)
    async def prowlarr_grab(guid: str, indexer_id: int, instance: str | None = None) -> Any:
        """Send a prowlarr_search result to the download client configured in Prowlarr."""
        c = state.s().get("prowlarr", instance)
        require_write(c)
        return await c.post("/search", json={"guid": guid, "indexerId": indexer_id})

    @tool(mcp)
    async def prowlarr_applications(instance: str | None = None) -> list:
        """Linked applications (Sonarr, Radarr…) and their sync level."""
        c = state.s().get("prowlarr", instance)
        apps = await c.get("/applications")
        return [pick(a, ["id", "name", "implementation", "syncLevel", "tags"]) for a in apps]

    @tool(mcp)
    async def prowlarr_sync_apps(instance: str | None = None) -> Any:
        """Force synchronization of the indexers to all applications."""
        c = state.s().get("prowlarr", instance)
        require_write(c)
        res = await c.post("/command", json={"name": "ApplicationIndexerSync"})
        return pick(res, ["id", "name", "status"])
