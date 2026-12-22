"""Check downloaded files before Sonarr/Radarr import them, and import them by hand."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import media
from ..client import ServiceClient, confirm_or_preview, require_write, tool
from ..state import state

ARR = ("sonarr", "radarr")
STUCK = {"importPending", "importBlocked", "importFailed"}


async def _candidates(c: ServiceClient, download_id: str | None, folder: str | None) -> list[dict]:
    if bool(download_id) == bool(folder):
        raise ToolError("Give either download_id (see arr_queue) or folder.")
    params = {"filterExistingFiles": "false"} | ({"downloadId": download_id} if download_id else {"folder": folder})
    files = await c.get("/manualimport", params=params) or []
    if c.cfg.type == "radarr":
        await _check_existing(c, files)
    return files


async def _check_existing(c: ServiceClient, files: list[dict]) -> None:
    """/manualimport of Radarr may leave out hasFile: ask for the movies themselves, a wrong "no" would lose a file."""
    ids = list({f["movie"]["id"] for f in files if (f.get("movie") or {}).get("id")})
    if len(ids) > 20:
        known = {m["id"]: m for m in await c.get("/movie")}
    else:
        found = await asyncio.gather(*(c.get(f"/movie/{i}") for i in ids), return_exceptions=True)
        known = {i: m for i, m in zip(ids, found, strict=True) if isinstance(m, dict)}
    for f in files:
        if movie := f.get("movie"):
            movie["hasFile"] = known[movie["id"]].get("hasFile", True) if movie.get("id") in known else True


def _target(f: dict) -> dict:
    """What Sonarr/Radarr recognised."""
    if movie := f.get("movie"):
        return {"movie_id": movie.get("id"), "title": f"{movie.get('title')} ({movie.get('year')})",
                "replaces_existing_file": bool(movie.get("hasFile"))}
    out: dict[str, Any] = {}
    if series := f.get("series"):
        out = {"series_id": series.get("id"), "title": series.get("title")}
    if episodes := f.get("episodes"):
        out["episodes"] = [{"id": e.get("id"), "number": f"S{e.get('seasonNumber', 0):02}E{e.get('episodeNumber', 0):02}",
                            "title": e.get("title")} for e in episodes]
        out["replaces_existing_file"] = any(e.get("hasFile") for e in episodes)
    return out


def _minutes(f: dict) -> float | None:
    if f.get("movie"):
        return f["movie"].get("runtime") or None
    return ((f.get("series") or {}).get("runtime") or 0) * len(f.get("episodes") or []) or None


async def _describe(f: dict) -> dict:
    out = {"path": f.get("path"), "size": f.get("size"), "recognised_as": _target(f) or None,
           "quality": ((f.get("quality") or {}).get("quality") or {}).get("name"),
           "languages": [x.get("name") for x in f.get("languages") or []], "release_group": f.get("releaseGroup"),
           "custom_format_score": f.get("customFormatScore"),
           "refused_because": [r.get("reason") for r in f.get("rejections") or []]}
    if media.roots():
        try:
            out["content"] = await media.analyze(f.get("path") or "", _minutes(f), f.get("folderName"))
        except ToolError as e:
            out["content"] = {"error": str(e)}
    return out


def register(mcp: MCPServer) -> None:
    @tool(mcp)
    async def media_files(path: str, recursive: bool = False, videos_only: bool = False, only_unlinked: bool = False,
                          limit: int = 200) -> dict:
        """List downloaded or library files (read-only). `links` = number of hard links: 2 or more means that the file is
        also in the library (or elsewhere) without using more space. only_unlinked=true with recursive=true and
        videos_only=true on the download folder finds files that were probably never imported; an import to another disk is
        a copy and also shows 1, so check with arr_history before concluding."""
        return await asyncio.to_thread(media.list_files, path, recursive, videos_only, only_unlinked, max(1, min(limit, 1000)))

    @tool(mcp)
    async def media_analyze(path: str, expected_minutes: float | None = None) -> dict:
        """Read the real content of a video file: resolution, codec, HDR, duration, audio and subtitle languages.
        `problems` lists the contradictions with its name (fake 4K, missing French audio, truncated file, sample…).
        An empty list means that nothing abnormal was seen in the headers; the whole video is not decoded."""
        return await media.analyze(path, expected_minutes)

    @mcp.tool(structured_output=False)
    async def media_screenshots(path: str, count: int = 4, at_minutes: list[float] | None = None) -> list[Any]:
        """SEE frames of a video file (8 at most), to check that it is the right movie or episode, its picture quality,
        burnt-in subtitles or a watermark. Spread over the video, or at the given minutes. Reads only."""
        out: list[Any] = []
        for minute, image in await media.screenshots(path, count, at_minutes):
            if image:
                out += [f"at {minute:g} min", Image(data=image, format="jpeg")]
            else:
                out.append(f"at {minute:g} min: no readable frame (after the end, incomplete or damaged file)")
        return out

    @tool(mcp)
    async def arr_import_check(instance: str | None = None, download_id: str | None = None, folder: str | None = None,
                               limit: int = 40) -> dict:
        """Check files waiting to be imported: what Sonarr/Radarr recognised, why it refuses them, and what the file really
        contains. With neither download_id nor folder: every blocked download of the queue. Changes nothing.
        Then, if it is right, use arr_import_files."""
        c = state.s().get(ARR, instance)
        if download_id or folder:
            downloads = [{"title": None, "id": download_id, "folder": folder}]
        else:
            q = await c.get("/queue", params={"pageSize": 5000, "includeUnknownSeriesItems": "true",
                                              "includeUnknownMovieItems": "true"})
            seen: dict[str, dict] = {}  # a season pack has one line per episode
            for r in q.get("records") or []:
                if r.get("downloadId") and r.get("trackedDownloadState") in STUCK:
                    seen.setdefault(r["downloadId"], {"title": r.get("title"), "id": r["downloadId"], "folder": None})
            downloads = list(seen.values())
        out, left = [], max(1, min(limit, 200))
        for d in downloads:
            if left <= 0:
                break
            row: dict[str, Any] = {k: v for k, v in (("title", d["title"]), ("download_id", d["id"])) if v}
            try:
                files = await _candidates(c, d["id"], d["folder"])
            except ToolError as e:
                if len(downloads) == 1:
                    raise
                out.append(row | {"error": str(e)})
                continue
            described = []
            for i in range(0, min(len(files), left), 4):
                described += await asyncio.gather(*(_describe(f) for f in files[i:min(i + 4, left)]))
            left -= len(described)
            out.append(row | {"files": described} | ({"not_shown": n} if (n := len(files) - len(described)) else {}))
        return {"instance": c.cfg.name, "downloads": out} | (
            {"downloads_not_shown": n} if (n := len(downloads) - len(out)) else {})

    @tool(mcp)
    async def arr_import_files(paths: list[str], instance: str | None = None, download_id: str | None = None,
                               folder: str | None = None, movie_id: int | None = None, series_id: int | None = None,
                               episode_ids: list[int] | None = None, mode: Literal["copy", "move"] = "copy",
                               confirm: bool = False) -> Any:
        """Make Sonarr/Radarr import these files even if it refused them. Run arr_import_check first, and pass the same
        download_id or folder (download_id if there is one, so that the queue is updated). May REPLACE the existing file:
        confirm=true required. movie_id, or series_id with episode_ids, corrects a wrong or missing match (episode_ids: one file
        at a time). mode="copy" keeps the original so that seeding goes on
        (hard link if enabled in Sonarr/Radarr); "move" removes it from the download folder."""
        c = state.s().get(ARR, instance)
        require_write(c)
        sonarr = c.cfg.type == "sonarr"
        if (sonarr and movie_id) or (not sonarr and (series_id or episode_ids)):
            raise ToolError("movie_id is for Radarr; series_id and episode_ids are for Sonarr.")
        if series_id and not episode_ids:
            raise ToolError("series_id needs episode_ids (see sonarr_episodes).")
        if (movie_id or episode_ids) and len(paths) != 1:
            raise ToolError("Correct the match of one file at a time.")
        found = {f.get("path"): f for f in await _candidates(c, download_id, folder)}
        if not paths or (missing := [p for p in paths if p not in found]):
            raise ToolError(f"Not among the files to import: {missing if paths else 'no path given'}")
        files, preview = [], []
        for path in dict.fromkeys(paths):
            f = found[path]
            entry = {"path": path, "folderName": f.get("folderName"), "quality": f.get("quality"),
                     "languages": f.get("languages") or [], "releaseGroup": f.get("releaseGroup"),
                     "indexerFlags": f.get("indexerFlags") or 0, "downloadId": download_id or f.get("downloadId")}
            if sonarr:
                entry["seriesId"] = series_id or (f.get("series") or {}).get("id")
                entry["episodeIds"] = episode_ids or [e["id"] for e in f.get("episodes") or []]
                entry["releaseType"] = f.get("releaseType") or "unknown"
                if not entry["seriesId"] or not entry["episodeIds"]:
                    raise ToolError(f"Series or episodes not recognised, give series_id and episode_ids: {path}")
            else:
                entry["movieId"] = movie_id or (f.get("movie") or {}).get("id")
                if not entry["movieId"]:
                    raise ToolError(f"Movie not recognised, give movie_id: {path}")
            files.append(entry)
            if not confirm:
                row = await _describe(f)
                if movie_id:
                    m = await c.get(f"/movie/{movie_id}")
                    row["will_be_imported_as"] = _target({"movie": m})
                elif episode_ids:
                    eps = [await c.get(f"/episode/{e}") for e in episode_ids]
                    if any(e.get("seriesId") != entry["seriesId"] for e in eps):
                        raise ToolError("These episodes belong to another series.")
                    row["will_be_imported_as"] = _target({"series": await c.get(f"/series/{entry['seriesId']}"), "episodes": eps})
                preview.append(row)
        if p := confirm_or_preview(confirm, "import_files", {"instance": c.cfg.name, "mode": mode, "files": preview}):
            return p
        # Never "auto": it moves the file when the download is no longer tracked, which breaks seeding
        res = await c.post("/command", json={"name": "ManualImport", "importMode": mode, "files": files})
        return {"command_id": res.get("id"), "status": res.get("status"), "files": len(files),
                "next": "The import runs in the background: check the result with arr_history."}
