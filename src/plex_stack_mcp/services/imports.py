"""Check downloaded files before Sonarr/Radarr import them, and import them by hand."""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from typing import Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import media
from ..client import ServiceClient, confirm_or_preview, require_write, tool
from ..state import state

ARR = ("sonarr", "radarr")
STUCK = {"importPending", "importBlocked", "importFailed"}
MAX_DETAILED = 5  # above this number of downloads, one line for each
CHECK_SECONDS = 90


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


async def _compare(c: ServiceClient, files: list[dict]) -> list[dict]:
    """How each file ranks against the one in place, in the same order as Sonarr/Radarr: position of the quality in the
    profile, then custom format score."""
    movies = c.cfg.type == "radarr"
    kind, param = ("moviefile", "movieFileIds") if movies else ("episodefile", "episodeFileIds")

    def targets(f: dict) -> list[dict]:
        return [m for m in [f.get("movie")] if m] if movies else f.get("episodes") or []

    def file_id(target: dict) -> int | None:
        return target.get("movieFileId" if movies else "episodeFileId") or (target.get("movieFile") or {}).get("id")

    ids = sorted({i for f in files for t in targets(f) if (i := file_id(t))})
    try:
        profiles, *parts = await asyncio.gather(
            c.get("/qualityprofile"), *(c.get(f"/{kind}", params={param: ids[i:i + 50]}) for i in range(0, len(ids), 50)))
    except ToolError:
        profiles, parts = [], []
    present = {x["id"]: x for part in parts for x in part}
    ranks = {p["id"]: {q["quality"]["id"]: i for i, item in enumerate(p.get("items") or [])
                       for q in item.get("items") or [item] if q.get("quality")} for p in profiles}

    def one(f: dict) -> dict:
        if not targets(f):
            return {"verdict": "not_recognised"}
        rank = ranks.get(((f.get("movie") if movies else f.get("series")) or {}).get("qualityProfileId"), {})

        def value(x: dict) -> tuple[int, int] | None:
            quality = ((x.get("quality") or {}).get("quality") or {}).get("id")
            return (rank[quality], x["customFormatScore"]) if quality in rank and x.get("customFormatScore") is not None else None

        new, found, old_files = value(f), set(), {}
        for t in targets(f):
            if not (i := file_id(t)):
                found.add("unknown" if t.get("hasFile") else "no_file_yet")
                continue
            old = value(present.get(i, {}))
            if new is None or old is None:
                found.add("unknown")
                continue
            old_files[i] = f"{present[i]['quality']['quality']['name']}, score {present[i]['customFormatScore']}"
            found.add("upgrade" if new > old else "lower" if new < old else "same_score")
        # A file with several episodes is only an upgrade if none of them gets worse
        verdict = next(v for v in ("unknown", "lower", "upgrade", "no_file_yet", "same_score") if v in found)
        # What the service itself says has the last word
        said = " ".join(r.get("reason") or "" for r in f.get("rejections") or []).lower()
        if "contains more episodes than this file" in said:
            verdict = "loses_an_episode"
        elif verdict == "same_score" and "already imported" in said:
            verdict = "already_imported"
        elif verdict in ("upgrade", "unknown") and re.search(r"\bnot an? (\S+ )*upgrade", said):
            verdict = "lower"
        return {"verdict": verdict} | ({"existing": sorted(set(old_files.values()))} if old_files else {})

    return [one(f) for f in files]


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


async def _describe(f: dict, compared: dict) -> dict:
    out = {"path": f.get("path"), "size": f.get("size"), "recognised_as": _target(f) or None,
           "quality": ((f.get("quality") or {}).get("quality") or {}).get("name"),
           "languages": [x.get("name") for x in f.get("languages") or []], "release_group": f.get("releaseGroup"),
           "custom_format_score": f.get("customFormatScore"), "compared_with_existing": compared,
           "refused_because": [r.get("reason") for r in f.get("rejections") or []]}
    if compared["verdict"] == "lower":
        out["problem"] = "not an upgrade: worse than the existing file by the quality profile and the custom format score"
    elif compared["verdict"] == "loses_an_episode":
        out["problem"] = "the existing file contains several episodes: at least one would be lost"
    if media.roots():
        try:
            out["content"] = await media.analyze(f.get("path") or "", _minutes(f), f.get("folderName"))
        except ToolError as e:
            out["content"] = {"error": str(e)}
    return out


async def _overview(c: ServiceClient, downloads: list[dict]) -> dict:
    """One line per download, without reading the files themselves."""
    deadline, slots = time.monotonic() + CHECK_SECONDS, asyncio.Semaphore(4)

    async def one(d: dict) -> dict:
        row = {"title": d["title"], "download_id": d["id"]}
        async with slots:
            if time.monotonic() > deadline:
                return row | {"error": "not checked, too long: ask for it with its download_id"}
            try:
                files = await _candidates(c, d["id"], d["folder"])
                compared = await _compare(c, files)
            except ToolError as e:
                return row | {"error": str(e)[:300]}
        if not files:
            return row | {"error": "no file found"}
        # A verdict that calls for no action needs no explanation
        reasons = Counter(r.get("reason") for f, v in zip(files, compared, strict=True) if v["verdict"] != "already_imported"
                          for r in f.get("rejections") or [])
        by_verdict: dict[str, Any] = {}
        for f, v in zip(files, compared, strict=True):
            entry = by_verdict.setdefault(v["verdict"], {"files": 0})
            entry["files"] += 1
            if "existing" in v and "example" not in entry:
                quality = ((f.get("quality") or {}).get("quality") or {}).get("name")
                entry["example"] = f"new: {quality}, score {f.get('customFormatScore')}; existing: {' / '.join(v['existing'])}"
        return row | {"verdicts": by_verdict} | ({"refused_because": [str(r)[:250] for r, _ in reasons.most_common(2)]} if reasons else {})

    return {"downloads": list(await asyncio.gather(*(one(d) for d in downloads))),
            "note": "the content of the files was not read: check it with download_id before importing"}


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
        contains. With neither download_id nor folder: every blocked download of the queue, on one line each if there are many
        (then ask for the details of one with its download_id). Changes nothing.
        `verdict` compares with the file in place by the rules of Sonarr/Radarr (order of the quality profile, then custom format
        score), and is the ONLY way to say which file is better: never the bitrate, size, codec or source.
        upgrade: import it. no_file_yet: import it if it is the right content. already_imported: nothing to import, only an old
        line of the queue. same_score, lower: not an upgrade, do not import. loses_an_episode: never import, the file in place contains several
        episodes. unknown: could not be compared, say so.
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
        if len(downloads) > MAX_DETAILED:
            return {"instance": c.cfg.name} | await _overview(c, downloads)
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
            described, compared = [], await _compare(c, files)
            for i in range(0, min(len(files), left), 4):
                described += await asyncio.gather(*(_describe(f, v) for f, v in list(zip(files, compared, strict=True))[i:min(i + 4, left)]))
            left -= len(described)
            out.append(row | {"verdicts": dict(Counter(v["verdict"] for v in compared)), "files": described} | ({"not_shown": n} if (n := len(files) - len(described)) else {}))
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
                actual, corrected = f, None
                if movie_id:
                    corrected = {"movie": await c.get(f"/movie/{movie_id}")}
                elif episode_ids:
                    eps = [await c.get(f"/episode/{e}") for e in episode_ids]
                    if any(e.get("seriesId") != entry["seriesId"] for e in eps):
                        raise ToolError("These episodes belong to another series.")
                    corrected = {"series": await c.get(f"/series/{entry['seriesId']}"), "episodes": eps}
                if corrected:
                    actual = f | corrected | {"rejections": []}  # they were about the wrong match
                row = await _describe(f, (await _compare(c, [actual]))[0])
                if corrected:
                    row["will_be_imported_as"] = _target(corrected)
                preview.append(row)
        if p := confirm_or_preview(confirm, "import_files", {"instance": c.cfg.name, "mode": mode, "files": preview}):
            return p
        # Never "auto": it moves the file when the download is no longer tracked, which breaks seeding
        res = await c.post("/command", json={"name": "ManualImport", "importMode": mode, "files": files})
        return {"command_id": res.get("id"), "status": res.get("status"), "files": len(files),
                "next": "The import runs in the background: check the result with arr_history."}
