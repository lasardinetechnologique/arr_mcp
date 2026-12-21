"""Plex Media Server : bibliothèques, recherche, et gestion des affiches / fonds personnalisés."""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from ..client import ServiceClient, confirm_or_preview, pick, require_write, tool
from ..state import state

# Numéros de type Plex utilisés pour l'édition / le verrouillage des champs
PLEX_TYPE = {"movie": 1, "show": 2, "season": 3, "episode": 4, "artist": 8, "album": 9,
             "track": 10, "photo": 13, "collection": 18}

ITEM_KEYS = ["ratingKey", "title", "type", "year", "parentTitle", "grandparentTitle", "index",
             "parentIndex", "librarySectionID", "librarySectionTitle", "thumb", "art", "addedAt",
             "viewCount", "leafCount", "viewedLeafCount", "childCount", "subtype"]

Kind = Literal["poster", "art"]  # poster = affiche / vignette ; art = fond (background)


def _mc(res: Any) -> dict:
    return (res or {}).get("MediaContainer", {}) if isinstance(res, dict) else {}


def _item(m: dict) -> dict:
    out = pick(m, ITEM_KEYS)
    locked = [f.get("name") for f in m.get("Field") or [] if f.get("locked")]
    if locked:
        out["lockedFields"] = locked
    return out


async def _meta(c: ServiceClient, rating_key: str) -> dict:
    items = _mc(await c.get(f"/library/metadata/{rating_key}")).get("Metadata") or []
    if not items:
        raise ToolError(f"Élément Plex introuvable : {rating_key}")
    return items[0]


async def _lock(c: ServiceClient, rating_key: str, kind: Kind, locked: bool) -> None:
    m = await _meta(c, rating_key)
    section = m.get("librarySectionID")
    type_num = PLEX_TYPE.get(m.get("type", ""))
    if section is None or type_num is None:
        raise ToolError(f"Impossible de verrouiller : section/type inconnus pour {rating_key}")
    field = "thumb" if kind == "poster" else "art"
    await c.put(f"/library/sections/{section}/all",
                params={"type": type_num, "id": rating_key, f"{field}.locked": int(locked)})


def register(mcp: FastMCP) -> None:
    @tool(mcp)
    async def plex_libraries(instance: str | None = None) -> list:
        """Liste les bibliothèques Plex (id de section, type, chemins)."""
        c = state.s().get("plex", instance)
        dirs = _mc(await c.get("/library/sections")).get("Directory") or []
        return [{"id": d.get("key"), "title": d.get("title"), "type": d.get("type"),
                 "agent": d.get("agent"), "scanner": d.get("scanner"),
                 "paths": [loc.get("path") for loc in d.get("Location") or []],
                 "refreshing": d.get("refreshing")} for d in dirs]

    @tool(mcp)
    async def plex_scan_library(section_id: str, instance: str | None = None, path: str | None = None,
                                force_metadata_refresh: bool = False) -> Any:
        """Scanne une bibliothèque (ou seulement un dossier `path`). force_metadata_refresh rafraîchit aussi toutes les métadonnées."""
        c = state.s().get("plex", instance)
        require_write(c)
        params: dict[str, Any] = {"path": path}
        if force_metadata_refresh:
            params["force"] = 1
        return await c.get(f"/library/sections/{section_id}/refresh", params=params)

    @tool(mcp)
    async def plex_search(query: str, instance: str | None = None, section_id: str | None = None,
                          limit: int = 20) -> list:
        """Recherche dans Plex (films, séries, saisons, épisodes, collections…). Renvoie les ratingKey."""
        c = state.s().get("plex", instance)
        hubs = _mc(await c.get("/hubs/search", params={"query": query, "limit": limit,
                                                         "sectionId": section_id})).get("Hub") or []
        out = []
        for h in hubs:
            for m in h.get("Metadata") or []:
                out.append(_item(m))
        return out[:limit * 2]

    @tool(mcp)
    async def plex_list_library(
        section_id: str,
        instance: str | None = None,
        item_type: Literal["movie", "show", "season", "episode", "artist", "album", "track", "collection"] | None = None,
        title_contains: str | None = None,
        unwatched_only: bool = False,
        sort: str = "titleSort",
        offset: int = 0,
        limit: int = 50,
    ) -> dict:
        """Parcourt le contenu d'une bibliothèque (paginé). item_type='collection' liste les collections."""
        c = state.s().get("plex", instance)
        params: dict[str, Any] = {"sort": sort, "X-Plex-Container-Start": offset, "X-Plex-Container-Size": limit,
                                  "includeFields": None}
        if item_type == "collection":
            path = f"/library/sections/{section_id}/collections"
        else:
            path = f"/library/sections/{section_id}/all"
            if item_type:
                params["type"] = PLEX_TYPE[item_type]
            if unwatched_only:
                params["unwatched"] = 1
        if title_contains:
            params["title"] = title_contains
        mc = _mc(await c.get(path, params=params))
        return {"total": mc.get("totalSize", mc.get("size")), "offset": offset,
                "items": [_item(m) for m in mc.get("Metadata") or []]}

    @tool(mcp)
    async def plex_get_item(rating_key: str, instance: str | None = None, include_children: bool = False) -> dict:
        """Détails d'un élément (ids externes, fichiers, champs verrouillés) ; include_children liste saisons/épisodes/éléments de collection."""
        c = state.s().get("plex", instance)
        m = await _meta(c, rating_key)
        out = _item(m)
        out["summary"] = (m.get("summary") or "")[:500]
        out["guids"] = [g.get("id") for g in m.get("Guid") or []]
        out["files"] = [p.get("file") for media in m.get("Media") or [] for p in media.get("Part") or []]
        if include_children:
            kids = _mc(await c.get(f"/library/metadata/{rating_key}/children")).get("Metadata") or []
            out["children"] = [_item(k) for k in kids]
        return out

    # -------------------------------------------------------------- artwork
    @tool(mcp)
    async def plex_list_artwork(rating_key: str, kind: Kind = "poster", instance: str | None = None) -> list:
        """Liste les affiches (poster) ou fonds (art) disponibles pour un élément ; 'selected' = celui utilisé.
        Le champ `key` sert à plex_select_artwork."""
        c = state.s().get("plex", instance)
        path = "posters" if kind == "poster" else "arts"
        items = _mc(await c.get(f"/library/metadata/{rating_key}/{path}")).get("Metadata") or []
        return [{"key": a.get("ratingKey"), "provider": a.get("provider"), "selected": bool(a.get("selected")),
                 "thumb": a.get("thumb")} for a in items]

    @tool(mcp)
    async def plex_set_artwork_from_url(rating_key: str, url: str, kind: Kind = "poster", lock: bool = True,
                                        instance: str | None = None) -> dict:
        """Définit une affiche/un fond personnalisé depuis une URL d'image (Plex la télécharge lui-même).
        lock=true empêche Plex de la remplacer lors d'un rafraîchissement. Marche pour films, séries,
        saisons, épisodes (vignette) et collections."""
        c = state.s().get("plex", instance)
        require_write(c)
        path = "posters" if kind == "poster" else "arts"
        await c.post(f"/library/metadata/{rating_key}/{path}", params={"url": url})
        if lock:
            await _lock(c, rating_key, kind, True)
        return {"ok": True, "rating_key": rating_key, "kind": kind, "locked": lock}

    @tool(mcp)
    async def plex_upload_artwork_file(rating_key: str, file_path: str, kind: Kind = "poster", lock: bool = True,
                                       instance: str | None = None) -> dict:
        """Envoie une image locale (chemin sur la machine qui exécute ce MCP, ex. C:\\Images\\affiche.jpg)
        comme affiche/fond personnalisé, puis la verrouille."""
        c = state.s().get("plex", instance)
        require_write(c)
        p = Path(file_path).expanduser()
        if not p.is_file():
            raise ToolError(f"Fichier introuvable : {p}")
        ctype = mimetypes.guess_type(p.name)[0] or "image/jpeg"
        if not ctype.startswith("image/"):
            raise ToolError(f"Ce n'est pas une image : {p} ({ctype})")
        path = "posters" if kind == "poster" else "arts"
        await c.post(f"/library/metadata/{rating_key}/{path}", content=p.read_bytes(),
                     headers={"Content-Type": ctype})
        if lock:
            await _lock(c, rating_key, kind, True)
        return {"ok": True, "rating_key": rating_key, "kind": kind, "file": str(p), "locked": lock}

    @tool(mcp)
    async def plex_select_artwork(rating_key: str, artwork_key: str, kind: Kind = "poster", lock: bool = True,
                                  instance: str | None = None) -> dict:
        """Sélectionne une affiche/un fond déjà disponible (artwork_key = `key` renvoyé par plex_list_artwork)."""
        c = state.s().get("plex", instance)
        require_write(c)
        path = "poster" if kind == "poster" else "art"
        await c.put(f"/library/metadata/{rating_key}/{path}", params={"url": artwork_key})
        if lock:
            await _lock(c, rating_key, kind, True)
        return {"ok": True, "rating_key": rating_key, "selected": artwork_key, "locked": lock}

    @tool(mcp)
    async def plex_lock_artwork(rating_key: str, locked: bool, kind: Kind = "poster",
                                instance: str | None = None) -> dict:
        """Verrouille/déverrouille l'affiche ou le fond (déverrouiller laisse Plex la remplacer au prochain rafraîchissement)."""
        c = state.s().get("plex", instance)
        require_write(c)
        await _lock(c, rating_key, kind, locked)
        return {"ok": True, "rating_key": rating_key, "kind": kind, "locked": locked}

    # -------------------------------------------------------------- divers
    @tool(mcp)
    async def plex_refresh_item(rating_key: str, instance: str | None = None) -> Any:
        """Rafraîchit les métadonnées d'un élément (les champs verrouillés sont conservés)."""
        c = state.s().get("plex", instance)
        require_write(c)
        return await c.put(f"/library/metadata/{rating_key}/refresh")

    @tool(mcp)
    async def plex_mark_watched(rating_key: str, watched: bool = True, instance: str | None = None) -> Any:
        """Marque un élément (film, épisode, saison, série) comme vu ou non vu pour le compte du token."""
        c = state.s().get("plex", instance)
        require_write(c)
        path = "/:/scrobble" if watched else "/:/unscrobble"
        return await c.get(path, params={"key": rating_key, "identifier": "com.plexapp.plugins.library"})

    @tool(mcp)
    async def plex_sessions(instance: str | None = None) -> list:
        """Lectures en cours (utilisateur, titre, lecteur, transcodage)."""
        c = state.s().get("plex", instance)
        rows = _mc(await c.get("/status/sessions")).get("Metadata") or []
        out = []
        for m in rows:
            row = _item(m)
            row["user"] = (m.get("User") or {}).get("title")
            row["player"] = pick(m.get("Player") or {}, ["product", "platform", "state", "address"])
            row["transcode"] = bool(m.get("TranscodeSession"))
            if m.get("duration"):
                row["progress"] = round(100 * (m.get("viewOffset") or 0) / m["duration"], 1)
            out.append(row)
        return out

    @tool(mcp)
    async def plex_recently_added(instance: str | None = None, limit: int = 20) -> list:
        """Derniers ajouts sur le serveur."""
        c = state.s().get("plex", instance)
        rows = _mc(await c.get("/library/recentlyAdded", params={"X-Plex-Container-Start": 0,
                                                                  "X-Plex-Container-Size": limit})).get("Metadata") or []
        return [_item(m) for m in rows]

    @tool(mcp)
    async def plex_empty_trash(section_id: str, instance: str | None = None, confirm: bool = False) -> Any:
        """Vide la corbeille d'une bibliothèque (éléments dont les fichiers ont disparu). DESTRUCTIF : confirm=true requis."""
        c = state.s().get("plex", instance)
        require_write(c)
        if p := confirm_or_preview(confirm, "plex_empty_trash", {"section_id": section_id}):
            return p
        return await c.put(f"/library/sections/{section_id}/emptyTrash")

    @tool(mcp)
    async def plex_delete_item(rating_key: str, instance: str | None = None, confirm: bool = False) -> Any:
        """Supprime un élément de Plex ET SES FICHIERS du disque (si la suppression est autorisée dans Plex).
        Préfère passer par Sonarr/Radarr. DESTRUCTIF : confirm=true requis."""
        c = state.s().get("plex", instance)
        require_write(c)
        m = await _meta(c, rating_key)
        if p := confirm_or_preview(confirm, "plex_delete_item", _item(m)):
            return p
        return await c.delete(f"/library/metadata/{rating_key}")
