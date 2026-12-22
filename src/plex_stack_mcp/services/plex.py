"""Plex Media Server: libraries, search, and management of custom posters / backgrounds."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import posters
from ..client import ServiceClient, confirm_or_preview, pick, require_write, tool
from ..state import state

# Plex type numbers used for editing / locking fields
PLEX_TYPE = {"movie": 1, "show": 2, "season": 3, "episode": 4, "artist": 8, "album": 9,
             "track": 10, "photo": 13, "collection": 18}

ITEM_KEYS = ["ratingKey", "title", "type", "year", "parentTitle", "grandparentTitle", "index",
             "parentIndex", "librarySectionID", "librarySectionTitle", "thumb", "art", "addedAt",
             "viewCount", "leafCount", "viewedLeafCount", "childCount", "subtype"]

IMAGE_TYPES = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG": "image/png", b"GIF8": "image/gif"}
Kind = Literal["poster", "art"]  # poster = poster / thumbnail; art = background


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
        raise ToolError(f"Plex item not found: {rating_key}")
    return items[0]


async def _lock(c: ServiceClient, rating_key: str, kind: Kind, locked: bool) -> None:
    m = await _meta(c, rating_key)
    section = m.get("librarySectionID")
    type_num = PLEX_TYPE.get(m.get("type", ""))
    if section is None or type_num is None:
        raise ToolError(f"Cannot lock: unknown section/type for {rating_key}")
    field = "thumb" if kind == "poster" else "art"
    await c.put(f"/library/sections/{section}/all",
                params={"type": type_num, "id": rating_key, f"{field}.locked": int(locked)})


async def _lock_and_check(c: ServiceClient, rating_key: str, kind: Kind) -> dict:
    """Lock, then ask Plex whether it is really locked; a second try if not."""
    name = "thumb" if kind == "poster" else "art"
    for _ in range(2):
        await _lock(c, rating_key, kind, True)
        fields = (await _meta(c, rating_key)).get("Field") or []
        if any(f.get("name") == name and f.get("locked") for f in fields):
            return {"locked": True, "lock_verified": True}
    return {"locked": True, "lock_verified": False}


async def _thumbnail(c: ServiceClient, thumb: str | None) -> Image | str:
    """Small version of a poster, resized by Plex; a short message if it cannot be read."""
    if not thumb:
        return "(no poster)"
    try:
        r = await c.get("/photo/:/transcode", raw=True, headers={"Accept": "image/*"},
                        params={"url": thumb, "width": 300, "height": 450, "minSize": 1, "upscale": 0})
    except ToolError as e:
        return f"(unreadable: {str(e)[:150]})"
    ctype = r.headers.get("content-type", "").split(";")[0]
    if not ctype.startswith("image/"):
        return f"(not an image: {ctype})"
    return Image(data=r.content, format=ctype.removeprefix("image/"))


async def _gallery(c: ServiceClient, entries: list[tuple[str, str | None]]) -> list[Any]:
    """Caption, image, caption, image…"""
    images = await asyncio.gather(*(_thumbnail(c, thumb) for _, thumb in entries))
    return [x for (caption, _), image in zip(entries, images) for x in (caption, image)]


async def _save_to_folder(c: ServiceClient, rating_key: str, image: bytes | None = None) -> str:
    """Copy the poster of a movie next to its video files (poster.jpg). Without `image`, the one selected in Plex.
    Never raises: Plex already has the poster at this point."""
    if not os.environ.get("POSTER_FOLDERS"):
        return "NOT saved in the movie folder: POSTER_FOLDERS is not set on the MCP server"
    try:
        m = await _meta(c, rating_key)
        if m.get("type") != "movie":
            return "not saved in the folder: movies only"
        files = [p["file"] for media in m.get("Media") or [] for p in media.get("Part") or [] if p.get("file")]
        folders = posters.movie_folders(files)
        if not folders:
            return "NOT saved in the folder: movie folder not found in POSTER_FOLDERS (same paths as in Plex?)"
        if image is None:
            listed = _mc(await c.get(f"/library/metadata/{rating_key}/posters")).get("Metadata") or []
            selected = next((p["key"] for p in listed if p.get("selected") and p.get("key")), None)
            if not selected:
                return "NOT saved in the folder: no poster selected in Plex"
            r = await c.get("/photo/:/transcode", raw=True, headers={"Accept": "image/jpeg"}, params={
                "url": selected, "width": 2000, "height": 3000, "minSize": 1, "upscale": 0, "format": "jpeg"})
            image = r.content
        for d in folders:
            await asyncio.to_thread(posters.save_poster, d, image)
        return "saved: " + ", ".join(str(d / "poster.jpg") for d in folders)
    except OSError as e:
        return f"NOT saved in the folder: {e.strerror} (check the user and the volume of the MCP container)"
    except ToolError as e:
        return f"NOT saved in the folder: {e}"


async def _poster_movie(c: ServiceClient, m: dict) -> posters.Movie:
    """Accepted titles and candidate posters: TMDB first (sorted by language), then the ones Plex knows (all its sources)."""
    kind = {"movie": "movie", "show": "tv"}.get(m.get("type", ""))
    if not kind:
        raise ToolError("Only movies and shows are supported.")
    tmdb_id = next((g["id"].removeprefix("tmdb://") for g in m.get("Guid") or []
                    if str(g.get("id")).startswith("tmdb://")), None)
    movie = posters.Movie(kind, tmdb_id or "")
    if tmdb_id:
        try:
            movie = await posters.find(kind, tmdb_id)
        except ToolError as e:
            movie.warning = f"TMDB not used: {e}"
    movie.titles = list(dict.fromkeys([*movie.titles, *(t for t in (m.get("title"), m.get("originalTitle")) if t)]))
    known = {p["url"].rsplit("/", 1)[-1] for p in movie.candidates}
    listed = _mc(await c.get(f"/library/metadata/{m['ratingKey']}/posters")).get("Metadata") or []
    movie.candidates += [{"url": p["ratingKey"], "thumb": p["thumb"], "language": None} for p in listed
                         if p.get("ratingKey") and p.get("thumb") and not p.get("selected")
                         and p["ratingKey"].rsplit("/", 1)[-1] not in known]
    return movie


def _artwork_preview(m: dict, kind: Kind, source: str, text_check: Any) -> dict:
    details = {"item": f"{m.get('title')} ({m.get('year')})", "kind": kind, "new_image": source}
    if text_check:
        details["text_on_poster"] = text_check
    return confirm_or_preview(False, "set_artwork", details) or {}


async def _large(c: ServiceClient, thumb: str) -> tuple[bytes, str]:
    r = await c.get("/photo/:/transcode", raw=True, headers={"Accept": "image/*"},
                    params={"url": thumb, "width": 780, "height": 1170, "minSize": 1, "upscale": 0})
    ctype = r.headers.get("content-type", "").split(";")[0]
    if not ctype.startswith("image/"):
        raise ToolError(f"Not an image: {ctype}")
    return r.content, ctype


async def _text_check(c: ServiceClient, m: dict, image: tuple[bytes, str] | None) -> Any:
    """What the vision model reads on a poster chosen by hand, shown before the confirmation."""
    if m.get("type") not in ("movie", "show") or not os.environ.get("OPENROUTER_API_KEY"):
        return None
    if image is None:
        return "not checked: look at the image before confirming"
    try:
        return (await posters.judge(*image, (await _poster_movie(c, m)).titles)).summary()
    except ToolError as e:
        return f"not checked: {e}"


async def _judge_current(c: ServiceClient, m: dict, movie: posters.Movie) -> tuple[posters.Verdict, Image]:
    data, ctype = await _large(c, m["thumb"])
    return await posters.judge(data, ctype, movie.titles), Image(data=data, format=ctype.removeprefix("image/"))


def register(mcp: MCPServer) -> None:
    @tool(mcp)
    async def plex_login(instance: str | None = None) -> dict:
        """Link Plex without a manual token. First call: returns a URL for the user to open and approve.
        Call again afterwards to finish. Also use it when Plex refuses the stored token."""
        c = state.s().get("plex", instance)
        if c.plex_auth is None:
            raise ToolError(f"[{c.cfg.name}] a Plex token is set in the configuration: remove it to use plex_login.")
        return await c.plex_auth.login(c)

    @tool(mcp)
    async def plex_libraries(instance: str | None = None) -> list:
        """List the Plex libraries (section id, type, paths)."""
        c = state.s().get("plex", instance)
        dirs = _mc(await c.get("/library/sections")).get("Directory") or []
        return [{"id": d.get("key"), "title": d.get("title"), "type": d.get("type"),
                 "agent": d.get("agent"), "scanner": d.get("scanner"),
                 "paths": [loc.get("path") for loc in d.get("Location") or []],
                 "refreshing": d.get("refreshing")} for d in dirs]

    @tool(mcp)
    async def plex_scan_library(section_id: str, instance: str | None = None, path: str | None = None,
                                force_metadata_refresh: bool = False) -> Any:
        """Scan a library (or only a `path` folder). force_metadata_refresh also refreshes all metadata."""
        c = state.s().get("plex", instance)
        require_write(c)
        params: dict[str, Any] = {"path": path}
        if force_metadata_refresh:
            params["force"] = 1
        return await c.get(f"/library/sections/{section_id}/refresh", params=params)

    @tool(mcp)
    async def plex_search(query: str, instance: str | None = None, section_id: str | None = None,
                          limit: int = 20) -> list:
        """Search Plex (movies, shows, seasons, episodes, collections…). Returns the ratingKeys."""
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
        """Browse a library's content (paginated). item_type='collection' lists the collections."""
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
        """Details of an item (external ids, files, locked fields); include_children lists seasons/episodes/collection items."""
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
        """List the posters (poster) or backgrounds (art) available for an item; 'selected' = the one in use.
        The `key` field is used by plex_select_artwork."""
        c = state.s().get("plex", instance)
        path = "posters" if kind == "poster" else "arts"
        items = _mc(await c.get(f"/library/metadata/{rating_key}/{path}")).get("Metadata") or []
        return [{"key": a.get("ratingKey"), "provider": a.get("provider"), "selected": bool(a.get("selected")),
                 "thumb": a.get("thumb")} for a in items]

    @mcp.tool(structured_output=False)
    async def plex_view_posters(rating_key: str, offset: int = 0, limit: int = 8,
                                instance: str | None = None) -> list[Any]:
        """SEE the posters available for an item (small images), only when the user asks to see them. To fix or replace a
        poster, use plex_find_poster instead: extra text cannot be read reliably at this size. If the user picks one, apply it
        with plex_select_artwork and the `key` of the caption. Page with offset (limit: 12 at most)."""
        c = state.s().get("plex", instance)
        items = _mc(await c.get(f"/library/metadata/{rating_key}/posters")).get("Metadata") or []
        page = items[offset:offset + max(1, min(limit, 12))]
        head = f"{len(items)} posters, showing {offset + 1}-{offset + len(page)}" if page else f"{len(items)} posters, none here"
        return [head, *await _gallery(c, [
            (f"key={a.get('ratingKey')} provider={a.get('provider')}{' SELECTED' if a.get('selected') else ''}",
             a.get("thumb")) for a in page])]

    @mcp.tool(structured_output=False)
    async def plex_review_posters(section_id: str, limit: int = 8, skip: int = 0,
                                  instance: str | None = None) -> list[Any]:
        """SEE the current poster of the library's items whose poster is not locked yet (locked = already reviewed).
        For each one: if it is fine, lock it with plex_lock_artwork; otherwise call plex_find_poster.
        Reviewed items leave the list, so call again with the same `skip`, which only counts the items left undecided."""
        c = state.s().get("plex", instance)
        rows = _mc(await c.get(f"/library/sections/{section_id}/all",
                               params={"sort": "addedAt:desc"})).get("Metadata") or []
        limit = max(1, min(limit, 12))
        todo: list[dict] = []
        # listings may omit the locked fields: read the full metadata, by batches, until the page is full
        for i in range(0, len(rows), 50):
            ids = ",".join(str(m["ratingKey"]) for m in rows[i:i + 50])
            full = _mc(await c.get(f"/library/metadata/{ids}")).get("Metadata") or []
            todo += [m for m in full if "thumb" not in _item(m).get("lockedFields", [])]
            if len(todo) >= skip + limit:
                break
        page = todo[skip:skip + limit]
        head = f"{len(page)} posters to review" if page else f"Nothing left to review ({len(rows)} items, {skip} skipped)"
        return [head, *await _gallery(c, [
            (f"rating_key={m.get('ratingKey')} {m.get('title')} ({m.get('year')})"
             + (f" original title: {m['originalTitle']}" if m.get("originalTitle") else ""), m.get("thumb")) for m in page])]

    @mcp.tool(structured_output=False)
    async def plex_check_poster(rating_key: str, instance: str | None = None) -> list[Any]:
        """Only check the current poster of a movie or show: a vision model reads its text and says whether it shows
        nothing but the title. Changes nothing. To replace a bad one, use plex_find_poster."""
        c = state.s().get("plex", instance)
        m = await _meta(c, rating_key)
        if not m.get("thumb"):
            raise ToolError("This item has no poster.")
        verdict, image = await _judge_current(c, m, await _poster_movie(c, m))
        result = "OK" if verdict.sure else "probably OK, to confirm" if verdict.ok else "NOT OK"
        locked = "thumb" in _item(m).get("lockedFields", [])
        return [f"{m.get('title')} ({m.get('year')}): {result}, locked={locked}. {verdict.summary()}", image]

    @mcp.tool(structured_output=False)
    async def plex_find_poster(rating_key: str, keep_if_ok: bool = False, apply: bool = True,
                               exclude_urls: list[str] | None = None, max_checked: int = 32,
                               instance: str | None = None) -> list[Any]:
        """THE tool to fix, change or replace the poster of a movie or show ("fix the image of X"). Searches TMDB and Plex's
        own sources for one showing only the title; a vision model reads the text of each candidate at full size. A sure match
        is applied and locked right away: nothing else to do. Otherwise nothing is changed and the closest ones are returned:
        show them and let the USER choose, never choose yourself, then apply with plex_select_artwork (artwork_key = its url).
        If POSTER_FOLDERS is set, the poster is also written as poster.jpg in the folder of the movie.
        keep_if_ok=true first checks the current poster, and just locks it if it is fine (useful to go through a library).
        If the user dislikes a result, call again with its URL in exclude_urls. apply=false only proposes."""
        c = state.s().get("plex", instance)
        if apply:
            require_write(c)
        m = await _meta(c, rating_key)
        name = f"{m.get('title')} ({m.get('year')})"
        movie = await _poster_movie(c, m)
        if keep_if_ok and m.get("thumb"):
            verdict, _ = await _judge_current(c, m, movie)
            if verdict.sure:
                saved = None
                if apply:
                    await _lock(c, rating_key, "poster", True)
                    saved = await _save_to_folder(c, rating_key)
                return [f"{name}: the current poster is fine{', now locked' if apply else ''}. {verdict.summary()}"
                        + (f" File: {saved}." if saved else "")]
        todo = [p for p in movie.candidates if p["url"] not in (exclude_urls or [])][:max(1, min(max_checked, 60))]
        checked: list[tuple[dict, posters.Verdict, Image]] = []
        failures: list[str] = []
        for i in range(0, len(todo), 8):  # by small batches, best candidates first: stop at the first sure one
            async def check(p: dict) -> tuple[dict, posters.Verdict, Image]:
                data, ctype = await (_large(c, p["thumb"]) if "thumb" in p else posters.download(p["preview"]))
                return p, await posters.judge(data, ctype, movie.titles), Image(data=data, format=ctype.removeprefix("image/"))
            for res in await asyncio.gather(*(check(p) for p in todo[i:i + 8]), return_exceptions=True):
                if isinstance(res, ToolError):
                    failures.append(str(res))
                elif isinstance(res, BaseException):
                    raise res
                else:
                    checked.append(res)
            if best := next((x for x in checked if x[1].sure), None):
                p, verdict, image = best
                head = f"{name}: url={p['url']} language={p['language']} {verdict.summary()}"
                if not apply:
                    return [f"Proposal for {head}", image]
                if "thumb" in p:
                    await c.put(f"/library/metadata/{rating_key}/poster", params={"url": p["url"]})
                else:
                    await c.post(f"/library/metadata/{rating_key}/posters", params={"url": p["url"]})
                await _lock(c, rating_key, "poster", True)
                if "thumb" in p or not os.environ.get("POSTER_FOLDERS"):
                    saved = await _save_to_folder(c, rating_key)
                else:
                    try:
                        full, _ = await posters.download(p["url"])
                    except ToolError as e:
                        saved = f"NOT saved in the folder: {e}"
                    else:
                        saved = await _save_to_folder(c, rating_key, full)
                return [f"Applied and locked. {head}" + (f" File: {saved}." if saved else ""), image]
        if failures and not checked:
            raise ToolError(f"No poster could be checked: {failures[0]}")
        # nothing sure: show the closest ones, title only first, then the least extra text
        checked.sort(key=lambda x: (not x[1].ok, len(x[1].other), -x[1].confidence))
        out: list[Any] = [f"{name}: no sure match among {len(checked)} posters checked "
                          f"({len(movie.candidates)} found), nothing changed. " + (f"{movie.warning}. " if movie.warning else "") +
                         ("Closest ones, the user must choose:" if checked else "")]
        for p, verdict, image in checked[:3]:
            out += [f"url={p['url']} language={p['language']} {verdict.summary()}", image]
        return out

    @tool(mcp)
    async def plex_set_artwork_from_url(rating_key: str, url: str, kind: Kind = "poster", lock: bool = True,
                                        instance: str | None = None, confirm: bool = False) -> dict:
        """Set a custom poster/background from an image URL (Plex downloads it itself).
        lock=true prevents Plex from replacing it on refresh. Works for movies, shows,
        seasons, episodes (thumbnail) and collections. For an image given or chosen by the user only (confirm=true required):
        to look for a better poster, use plex_find_poster."""
        c = state.s().get("plex", instance)
        require_write(c)
        if not confirm:
            m = await _meta(c, rating_key)
            image = await posters.download(url) if url.startswith(posters.TMDB_IMAGES + "/") else None
            return _artwork_preview(m, kind, url, await _text_check(c, m, image) if kind == "poster" else None)
        path = "posters" if kind == "poster" else "arts"
        await c.post(f"/library/metadata/{rating_key}/{path}", params={"url": url})
        locked = await _lock_and_check(c, rating_key, kind) if lock else {"locked": False}
        saved = await _save_to_folder(c, rating_key) if kind == "poster" else None
        return {"ok": True, "rating_key": rating_key, "kind": kind, **locked} | ({"file": saved} if saved else {})

    @tool(mcp)
    async def plex_upload_artwork_file(rating_key: str, file_path: str, kind: Kind = "poster", lock: bool = True,
                                       instance: str | None = None, confirm: bool = False) -> dict:
        """Upload a local image (path on the machine running this MCP, e.g. C:\\Images\\poster.jpg)
        as a custom poster/background, then lock it. confirm=true required."""
        c = state.s().get("plex", instance)
        require_write(c)
        p = Path(file_path).expanduser()
        if not p.is_file():
            raise ToolError(f"File not found: {p}")
        with p.open("rb") as f:
            head = f.read(12)
        ctype = next((t for magic, t in IMAGE_TYPES.items() if head.startswith(magic)), None)
        if head[:4] == b"RIFF" and head[8:] == b"WEBP":
            ctype = "image/webp"
        if ctype is None:  # judged on the content: the file is sent to Plex and to the vision model
            raise ToolError(f"Not an image (JPEG, PNG, GIF or WebP): {p}")
        image = await asyncio.to_thread(p.read_bytes)
        if not confirm:
            m = await _meta(c, rating_key)
            return _artwork_preview(m, kind, str(p), await _text_check(c, m, (image, ctype)) if kind == "poster" else None)
        path = "posters" if kind == "poster" else "arts"
        await c.post(f"/library/metadata/{rating_key}/{path}", content=image,
                     headers={"Content-Type": ctype})
        locked = await _lock_and_check(c, rating_key, kind) if lock else {"locked": False}
        # The original rather than the copy recompressed by Plex, which would degrade a poster.jpg taken from this folder
        original = image if ctype == "image/jpeg" else None
        saved = await _save_to_folder(c, rating_key, original) if kind == "poster" else None
        return {"ok": True, "rating_key": rating_key, "kind": kind, "file": str(p), **locked} | (
            {"saved": saved} if saved else {})

    @tool(mcp)
    async def plex_select_artwork(rating_key: str, artwork_key: str, kind: Kind = "poster", lock: bool = True,
                                  instance: str | None = None, confirm: bool = False) -> dict:
        """Apply the poster/background that the USER chose among the available ones (artwork_key = `key` of plex_view_posters or
        plex_list_artwork, or `url` of plex_find_poster). Never choose yourself: plex_find_poster does it. confirm=true required."""
        c = state.s().get("plex", instance)
        require_write(c)
        path = "poster" if kind == "poster" else "art"
        listed = _mc(await c.get(f"/library/metadata/{rating_key}/{path}s")).get("Metadata") or []
        known = next((a for a in listed if a.get("ratingKey") == artwork_key), None)
        from_tmdb = known is None and kind == "poster" and artwork_key.startswith(posters.TMDB_IMAGES + "/")
        if known is None and not from_tmdb:
            raise ToolError("Unknown artwork_key: copy it exactly from plex_view_posters, plex_list_artwork or plex_find_poster.")
        if not confirm:
            m = await _meta(c, rating_key)
            check = None
            if kind == "poster":
                image = await posters.download(artwork_key) if from_tmdb else (
                    await _large(c, known["thumb"]) if known.get("thumb") else None)
                check = await _text_check(c, m, image)
            return _artwork_preview(m, kind, artwork_key, check)
        if from_tmdb:
            await c.post(f"/library/metadata/{rating_key}/posters", params={"url": artwork_key})
        else:
            await c.put(f"/library/metadata/{rating_key}/{path}", params={"url": artwork_key})
        locked = await _lock_and_check(c, rating_key, kind) if lock else {"locked": False}
        saved = await _save_to_folder(c, rating_key) if kind == "poster" else None
        return {"ok": True, "rating_key": rating_key, "selected": artwork_key, **locked} | (
            {"file": saved} if saved else {})

    @tool(mcp)
    async def plex_save_poster(rating_key: str, instance: str | None = None) -> dict:
        """Write the current Plex poster of a movie as poster.jpg in its folder, next to the video, replacing the existing one.
        The tools that change a poster already do it: only useful if they reported "NOT saved"."""
        c = state.s().get("plex", instance)
        require_write(c)
        return {"rating_key": rating_key, "file": await _save_to_folder(c, rating_key)}

    @tool(mcp)
    async def plex_lock_artwork(rating_key: str, locked: bool, kind: Kind = "poster",
                                instance: str | None = None) -> dict:
        """Lock/unlock the poster or background (unlocking lets Plex replace it on the next refresh)."""
        c = state.s().get("plex", instance)
        require_write(c)
        await _lock(c, rating_key, kind, locked)
        return {"ok": True, "rating_key": rating_key, "kind": kind, "locked": locked}

    # -------------------------------------------------------------- misc
    @tool(mcp)
    async def plex_refresh_item(rating_key: str, instance: str | None = None) -> Any:
        """Refresh an item's metadata (locked fields are preserved)."""
        c = state.s().get("plex", instance)
        require_write(c)
        return await c.put(f"/library/metadata/{rating_key}/refresh")

    @tool(mcp)
    async def plex_mark_watched(rating_key: str, watched: bool = True, instance: str | None = None) -> Any:
        """Mark an item (movie, episode, season, show) as watched or unwatched for the token's account."""
        c = state.s().get("plex", instance)
        require_write(c)
        path = "/:/scrobble" if watched else "/:/unscrobble"
        return await c.get(path, params={"key": rating_key, "identifier": "com.plexapp.plugins.library"})

    @tool(mcp)
    async def plex_sessions(instance: str | None = None) -> list:
        """Current playback sessions (user, title, player, transcoding)."""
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
        """Most recently added items on the server."""
        c = state.s().get("plex", instance)
        rows = _mc(await c.get("/library/recentlyAdded", params={"X-Plex-Container-Start": 0,
                                                                  "X-Plex-Container-Size": limit})).get("Metadata") or []
        return [_item(m) for m in rows]

    @tool(mcp)
    async def plex_empty_trash(section_id: str, instance: str | None = None, confirm: bool = False) -> Any:
        """Empty a library's trash (items whose files have disappeared). DESTRUCTIVE: confirm=true required."""
        c = state.s().get("plex", instance)
        require_write(c)
        if p := confirm_or_preview(confirm, "plex_empty_trash", {"section_id": section_id}):
            return p
        return await c.put(f"/library/sections/{section_id}/emptyTrash")

    @tool(mcp)
    async def plex_delete_item(rating_key: str, instance: str | None = None, confirm: bool = False) -> Any:
        """Delete an item from Plex AND ITS FILES from disk (if deletion is allowed in Plex).
        Prefer going through Sonarr/Radarr. DESTRUCTIVE: confirm=true required."""
        c = state.s().get("plex", instance)
        require_write(c)
        m = await _meta(c, rating_key)
        if p := confirm_or_preview(confirm, "plex_delete_item", _item(m)):
            return p
        return await c.delete(f"/library/metadata/{rating_key}")
