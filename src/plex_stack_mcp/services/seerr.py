"""Seerr / Overseerr / Jellyseerr (API /api/v1)."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from ..client import confirm_or_preview, pick, require_write, tool
from ..state import state

REQUEST_STATUS = {1: "pending", 2: "approved", 3: "declined", 4: "failed", 5: "completed"}
MEDIA_STATUS = {1: "unknown", 2: "pending", 3: "processing", 4: "partially_available", 5: "available",
                6: "blocklisted", 7: "deleted"}


def _media_info(mi: dict | None) -> dict:
    mi = mi or {}
    return {"mediaId": mi.get("id"), "tmdbId": mi.get("tmdbId"), "tvdbId": mi.get("tvdbId"),
            "status": MEDIA_STATUS.get(mi.get("status"), mi.get("status")),
            "status4k": MEDIA_STATUS.get(mi.get("status4k"), mi.get("status4k"))}


def _request(r: dict) -> dict:
    return {
        "id": r.get("id"),
        "status": REQUEST_STATUS.get(r.get("status"), r.get("status")),
        "type": r.get("type"),
        "is4k": r.get("is4k"),
        "createdAt": r.get("createdAt"),
        "requestedBy": (r.get("requestedBy") or {}).get("displayName"),
        "modifiedBy": (r.get("modifiedBy") or {}).get("displayName"),
        "seasons": [s.get("seasonNumber") for s in r.get("seasons") or [] if isinstance(s, dict)] or None,
        "serverId": r.get("serverId"), "profileId": r.get("profileId"), "rootFolder": r.get("rootFolder"),
        "media": _media_info(r.get("media")),
    }


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def seerr_search(query: str, instance: str | None = None, page: int = 1) -> list:
        """Recherche films/séries dans Seerr (TMDB) avec leur statut de disponibilité/demande."""
        c = state.s().get("seerr", instance)
        res = await c.get("/search", params={"query": query, "page": page})
        return [{"mediaType": r.get("mediaType"), "tmdbId": r.get("id"),
                 "title": r.get("title") or r.get("name"),
                 "date": r.get("releaseDate") or r.get("firstAirDate"),
                 **({"availability": _media_info(r.get("mediaInfo"))} if r.get("mediaInfo") else {})}
                for r in res.get("results", []) if r.get("mediaType") in ("movie", "tv")]

    @tool(mcp)
    async def seerr_requests(
        instance: str | None = None,
        filter: Literal["all", "approved", "available", "pending", "processing", "unavailable", "failed",
                        "deleted", "completed"] = "pending",
        sort: Literal["added", "modified"] = "added",
        take: int = 20,
        skip: int = 0,
        requested_by_user_id: int | None = None,
    ) -> dict:
        """Liste les demandes (par défaut celles en attente de validation)."""
        c = state.s().get("seerr", instance)
        res = await c.get("/request", params={"filter": filter, "sort": sort, "take": take, "skip": skip,
                                               "requestedBy": requested_by_user_id})
        return {"pageInfo": res.get("pageInfo"), "results": [_request(r) for r in res.get("results", [])]}

    @tool(mcp)
    async def seerr_request_action(request_id: int, action: Literal["approve", "decline", "retry"],
                                   instance: str | None = None) -> dict:
        """Approuve, refuse ou relance une demande."""
        c = state.s().get("seerr", instance)
        require_write(c)
        res = await c.post(f"/request/{request_id}/{action}")
        return _request(res) if isinstance(res, dict) and "id" in res else res

    @tool(mcp)
    async def seerr_create_request(
        media_type: Literal["movie", "tv"],
        tmdb_id: int,
        instance: str | None = None,
        seasons: list[int] | None = None,
        is4k: bool = False,
        server_id: int | None = None,
        profile_id: int | None = None,
        root_folder: str | None = None,
        user_id: int | None = None,
    ) -> dict:
        """Crée une demande (séries : seasons=[1,2] ou vide pour toutes). server_id choisit l'instance
        Sonarr/Radarr côté Seerr (ex. anime / remux)."""
        c = state.s().get("seerr", instance)
        require_write(c)
        body: dict[str, Any] = {"mediaType": media_type, "mediaId": tmdb_id, "is4k": is4k}
        if media_type == "tv":
            body["seasons"] = seasons or "all"
        for key, val in (("serverId", server_id), ("profileId", profile_id), ("rootFolder", root_folder),
                         ("userId", user_id)):
            if val is not None:
                body[key] = val
        return _request(await c.post("/request", json=body))

    @tool(mcp)
    async def seerr_delete_request(request_id: int, instance: str | None = None, confirm: bool = False) -> Any:
        """Supprime une demande. DESTRUCTIF : confirm=true requis."""
        c = state.s().get("seerr", instance)
        require_write(c)
        if not confirm:
            return confirm_or_preview(False, "seerr_delete_request", _request(await c.get(f"/request/{request_id}")))
        return await c.delete(f"/request/{request_id}")

    @tool(mcp)
    async def seerr_media(media_type: Literal["movie", "tv"], tmdb_id: int, instance: str | None = None) -> dict:
        """Fiche d'un film/série dans Seerr (statut, demandes associées, saisons)."""
        c = state.s().get("seerr", instance)
        m = await c.get(f"/{media_type}/{tmdb_id}")
        mi = m.get("mediaInfo") or {}
        return {"title": m.get("title") or m.get("name"), "tmdbId": m.get("id"),
                "date": m.get("releaseDate") or m.get("firstAirDate"),
                "seasons": [pick(s, ["seasonNumber", "episodeCount", "name"]) for s in m.get("seasons") or []] or None,
                "availability": _media_info(mi),
                "requests": [_request(r) for r in mi.get("requests") or []]}

    @tool(mcp)
    async def seerr_delete_media(media_id: int, instance: str | None = None, confirm: bool = False) -> Any:
        """Efface les données d'un média dans Seerr (mediaId, pas tmdbId ; ne touche pas aux fichiers). DESTRUCTIF : confirm=true requis."""
        c = state.s().get("seerr", instance)
        require_write(c)
        if p := confirm_or_preview(confirm, "seerr_delete_media", {"mediaId": media_id}):
            return p
        return await c.delete(f"/media/{media_id}")

    @tool(mcp)
    async def seerr_users(instance: str | None = None, take: int = 50, skip: int = 0) -> list:
        """Utilisateurs Seerr (id, nom, nombre de demandes, permissions)."""
        c = state.s().get("seerr", instance)
        res = await c.get("/user", params={"take": take, "skip": skip, "sort": "displayname"})
        return [pick(u, ["id", "displayName", "email", "userType", "permissions", "requestCount",
                         "movieQuotaLimit", "tvQuotaLimit", "createdAt"]) for u in res.get("results", [])]

    @tool(mcp)
    async def seerr_issues(instance: str | None = None, filter: Literal["open", "resolved", "all"] = "open",
                           take: int = 20, skip: int = 0) -> list:
        """Signalements de problèmes (vidéo, audio, sous-titres…)."""
        c = state.s().get("seerr", instance)
        res = await c.get("/issue", params={"filter": filter, "take": take, "skip": skip, "sort": "added"})
        kinds = {1: "video", 2: "audio", 3: "subtitles", 4: "other"}
        return [{"id": i.get("id"), "type": kinds.get(i.get("issueType"), i.get("issueType")),
                 "status": {1: "open", 2: "resolved"}.get(i.get("status"), i.get("status")),
                 "season": i.get("problemSeason"), "episode": i.get("problemEpisode"),
                 "createdBy": (i.get("createdBy") or {}).get("displayName"),
                 "media": _media_info(i.get("media")),
                 "comments": [cm.get("message") for cm in i.get("comments") or []]}
                for i in res.get("results", [])]

    @tool(mcp)
    async def seerr_issue_update(issue_id: int, instance: str | None = None,
                                 status: Literal["open", "resolved"] | None = None,
                                 comment: str | None = None) -> dict:
        """Commente et/ou change le statut d'un signalement."""
        c = state.s().get("seerr", instance)
        require_write(c)
        done: dict[str, Any] = {"issue_id": issue_id}
        if comment:
            await c.post(f"/issue/{issue_id}/comment", json={"message": comment})
            done["commented"] = True
        if status:
            await c.post(f"/issue/{issue_id}/{status}")
            done["status"] = status
        return done
