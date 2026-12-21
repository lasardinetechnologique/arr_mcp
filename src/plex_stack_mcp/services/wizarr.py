"""Wizarr (API REST /api, clé X-API-Key). Routes vérifiées sur la spec Swagger de Wizarr v2026.12.1."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from ..client import confirm_or_preview, require_write, tool
from ..state import state


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def wizarr_users(instance: str | None = None, username: str | None = None,
                           email: str | None = None) -> Any:
        """Liste les utilisateurs gérés par Wizarr (serveur, expiration), avec filtre optionnel."""
        c = state.s().get("wizarr", instance)
        return await c.get("/users", params={"username": username, "email": email})

    @tool(mcp)
    async def wizarr_set_user_enabled(user_id: int, enabled: bool, instance: str | None = None) -> Any:
        """Active ou désactive l'accès d'un utilisateur (réversible, contrairement à la suppression)."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        return await c.post(f"/users/{user_id}/{'enable' if enabled else 'disable'}")

    @tool(mcp)
    async def wizarr_extend_user(user_id: int, days: int = 30, instance: str | None = None) -> Any:
        """Prolonge l'accès d'un utilisateur de `days` jours."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        return await c.post(f"/users/{user_id}/extend", json={"days": days})

    @tool(mcp)
    async def wizarr_set_user_expiry(user_id: int, expires: str | None, instance: str | None = None) -> Any:
        """Fixe la date d'expiration d'un utilisateur (ISO, ex. 2027-06-30T00:00:00) ou None pour un accès illimité."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        return await c.put(f"/users/{user_id}/update-expiry", json={"expires": expires})

    @tool(mcp)
    async def wizarr_reset_password(user_id: int, instance: str | None = None) -> Any:
        """Crée un lien de réinitialisation du mot de passe pour un utilisateur."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        return await c.post(f"/users/{user_id}/reset-password")

    @tool(mcp)
    async def wizarr_delete_user(user_id: int, instance: str | None = None, confirm: bool = False) -> Any:
        """Supprime un utilisateur (et son accès au serveur média). DESTRUCTIF : confirm=true requis.
        Préfère wizarr_set_user_enabled(enabled=false) si c'est temporaire."""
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
        """Liste les invitations (code, lien, statut, expiration, bibliothèques)."""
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
        """Crée une invitation. expires_in_days = validité du lien (1, 7, 30 ou None = sans limite) ;
        duration_days = durée de l'accès accordé (None = illimité) ; library_ids = bibliothèques
        (vide = réglage global) ; server_ids par défaut = tous les serveurs."""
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
        """Supprime une invitation. DESTRUCTIF : confirm=true requis."""
        c = state.s().get("wizarr", instance)
        require_write(c)
        if p := confirm_or_preview(confirm, "wizarr_delete_invitation", {"invitation_id": invitation_id}):
            return p
        return await c.delete(f"/invitations/{invitation_id}")

    @tool(mcp)
    async def wizarr_libraries_and_servers(instance: str | None = None) -> dict:
        """Bibliothèques et serveurs média connus de Wizarr (ids à utiliser pour les invitations)."""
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
        """Statistiques de visionnage : totaux (stats), par utilisateur (users) ou par film/série (content)."""
        c = state.s().get("wizarr", instance)
        params: dict[str, Any] = {"days": days, "username": username}
        if view != "stats":
            params["limit"] = limit
        return await c.get(f"/activity/{view}", params=params)

    @tool(mcp)
    async def wizarr_status(instance: str | None = None) -> dict:
        """Version et compteurs (utilisateurs, invitations en attente/expirées)."""
        c = state.s().get("wizarr", instance)
        return {**(await c.get("/version")), **(await c.get("/status"))}
