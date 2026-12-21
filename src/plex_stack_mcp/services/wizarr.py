"""Wizarr (REST API /api, X-API-Key header). Routes verified against the Wizarr v2026.12.1 Swagger spec."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.mcpserver import MCPServer

from ..client import confirm_or_preview, require_write, tool
from ..state import state


def register(mcp: MCPServer) -> None:
    @tool(mcp)
    async def wizarr_users(instance: str | None = None, username: str | None = None,
                           email: str | None = None) -> Any:
        """List the users managed by Wizarr (server, expiry), with optional filter."""
        c = state.s().get("wizarr", instance)
        return await c.get("/users", params={"username": username, "email": email})

    @tool(mcp)
    async def wizarr_set_user_enabled(user_id: int, enabled: bool, instance: str | None = None) -> Any:
        """Enable or disable a user's access (reversible, unlike deletion)."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        return await c.post(f"/users/{user_id}/{'enable' if enabled else 'disable'}")

    @tool(mcp)
    async def wizarr_extend_user(user_id: int, days: int = 30, instance: str | None = None) -> Any:
        """Extend a user's access by `days` days."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        return await c.post(f"/users/{user_id}/extend", json={"days": days})

    @tool(mcp)
    async def wizarr_set_user_expiry(user_id: int, expires: str | None, instance: str | None = None) -> Any:
        """Set a user's expiry date (ISO, e.g. 2027-06-30T00:00:00) or None for unlimited access."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        return await c.put(f"/users/{user_id}/update-expiry", json={"expires": expires})

    @tool(mcp)
    async def wizarr_reset_password(user_id: int, instance: str | None = None) -> Any:
        """Create a password reset link for a user."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        return await c.post(f"/users/{user_id}/reset-password")

    @tool(mcp)
    async def wizarr_delete_user(user_id: int, instance: str | None = None, confirm: bool = False) -> Any:
        """Delete a user (and their access to the media server). DESTRUCTIVE: confirm=true required.
        Prefer wizarr_set_user_enabled(enabled=false) if it is temporary."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        if not confirm:
            users = (await c.get("/users")).get("users", [])
            match = next((u for u in users if u.get("id") == user_id), {"user_id": user_id})
            return confirm_or_preview(False, "wizarr_delete_user", match)
        return await c.delete(f"/users/{user_id}")

    @tool(mcp)
    async def wizarr_invitations(instance: str | None = None,
                                 status: Literal["all", "pending", "used", "expired"] = "all") -> Any:
        """List invitations (code, link, status, expiry, libraries)."""
        c = state.s().get("wizarr", instance)
        res = await c.get("/invitations")
        if status != "all" and isinstance(res, dict):
            res["invitations"] = [i for i in res.get("invitations", []) if i.get("status") == status]
            res["count"] = len(res["invitations"])
        return res

    @tool(mcp)
    async def wizarr_create_invitation(
        instance: str | None = None,
        expires_in_days: Literal[1, 7, 30] | None = 7,
        duration_days: int | None = None,
        library_ids: list[int] | None = None,
        server_ids: list[int] | None = None,
    ) -> Any:
        """Create an invitation. expires_in_days = link validity (1, 7, 30 or None = no limit);
        duration_days = length of the access granted (None = unlimited); library_ids = libraries
        (empty = global setting); server_ids defaults to all servers."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        if not server_ids:
            servers = await c.get("/servers")
            items = servers.get("servers", servers) if isinstance(servers, dict) else servers
            server_ids = [s["id"] for s in items]
        body: dict[str, Any] = {
            "server_ids": server_ids,
            "expires_in_days": expires_in_days,
            "duration": str(duration_days) if duration_days else "unlimited",
            "unlimited": not duration_days,
        }
        if library_ids:
            body["library_ids"] = library_ids
        return await c.post("/invitations", json=body)

    @tool(mcp)
    async def wizarr_delete_invitation(invitation_id: int, instance: str | None = None, confirm: bool = False) -> Any:
        """Delete an invitation. DESTRUCTIVE: confirm=true required."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        if p := confirm_or_preview(confirm, "wizarr_delete_invitation", {"invitation_id": invitation_id}):
            return p
        return await c.delete(f"/invitations/{invitation_id}")

    @tool(mcp)
    async def wizarr_libraries_and_servers(instance: str | None = None) -> dict:
        """Libraries and media servers known to Wizarr (ids to use for invitations)."""
        c = state.s().get("wizarr", instance)
        return {"libraries": await c.get("/libraries"), "servers": await c.get("/servers")}

    @tool(mcp)
    async def wizarr_activity(
        instance: str | None = None,
        view: Literal["stats", "users", "content"] = "stats",
        days: int | None = 30,
        username: str | None = None,
        limit: int | None = 20,
    ) -> Any:
        """Viewing statistics: totals (stats), per user (users) or per movie/series (content)."""
        c = state.s().get("wizarr", instance)
        params: dict[str, Any] = {"days": days, "username": username}
        if view != "stats":
            params["limit"] = limit
        return await c.get(f"/activity/{view}", params=params)

    @tool(mcp)
    async def wizarr_status(instance: str | None = None) -> dict:
        """Version and counters (users, pending/expired invitations)."""
        c = state.s().get("wizarr", instance)
        return {**(await c.get("/version")), **(await c.get("/status"))}
