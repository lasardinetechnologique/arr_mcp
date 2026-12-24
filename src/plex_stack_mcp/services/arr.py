"""Sonarr / Radarr (multiple instances: sonarr, sonarr_anime, radarr, radarr_remux…)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from ..client import ServiceClient, confirm_or_preview, pick, require_write, tool
from ..state import state

ARR = ("sonarr", "radarr")

SERIES_KEYS = ["id", "title", "year", "tvdbId", "imdbId", "status", "monitored", "seriesType",
               "qualityProfileId", "path", "tags", "added"]
MOVIE_KEYS = ["id", "title", "year", "tmdbId", "imdbId", "status", "monitored", "hasFile",
              "qualityProfileId", "minimumAvailability", "path", "tags", "added", "sizeOnDisk"]


def _series_summary(s: dict) -> dict:
    out = pick(s, SERIES_KEYS)
    st = s.get("statistics") or {}
    out["episodes"] = f"{st.get('episodeFileCount', 0)}/{st.get('episodeCount', 0)}"
    out["sizeOnDisk"] = st.get("sizeOnDisk")
    out["seasons"] = [
        {"n": se.get("seasonNumber"), "monitored": se.get("monitored"),
         "files": (se.get("statistics") or {}).get("episodeFileCount")}
        for se in s.get("seasons") or []
    ]
    return out


def _languages(value: str | None) -> str | None:
    """"fre/fre/eng" -> "fre/eng"."""
    return "/".join(dict.fromkeys(x.strip() for x in (value or "").split("/") if x.strip())) or None


def _file_languages(f: dict) -> dict:
    """Languages of the tracks really present in the file (read by Sonarr/Radarr, not guessed from its name)."""
    info = f.get("mediaInfo") or {}
    return {"audio": _languages(info.get("audioLanguages")), "subtitles": _languages(info.get("subtitles"))}


def _file_origin(e: dict) -> dict:
    f = e["episodeFile"]
    return {"minutes_expected": e.get("runtime"), "duration": (f.get("mediaInfo") or {}).get("runTime"), "size": f.get("size"),
            "release": f.get("sceneName") or f.get("originalFilePath"), "added": f.get("dateAdded")}


def _audio_tracks(f: dict) -> list[str]:
    """One line per track, e.g. "fre, VFF, EAC3 5.1": the title often tells VFF, VFQ or VO apart."""
    return [", ".join(str(x) for x in (t.get("language"), t.get("title"),
                                       f"{t.get('codec') or ''} {t.get('channels') or ''}".strip()) if x)
            for t in (f.get("mediaInfo") or {}).get("audioStreams") or []]


def _movie_summary(m: dict) -> dict:
    out = pick(m, MOVIE_KEYS)
    mf = m.get("movieFile")
    if mf:
        out["file"] = {
            "id": mf.get("id"),
            "path": mf.get("relativePath"),
            "size": mf.get("size"),
            "quality": ((mf.get("quality") or {}).get("quality") or {}).get("name"),
            **_file_languages(mf),
        }
    return out


async def _defaults(c: ServiceClient, profile_id: int | None, root: str | None) -> tuple[int, str]:
    if profile_id is None:
        profiles = await c.get("/qualityprofile")
        if not profiles:
            raise ToolError("No quality profile found")
        profile_id = profiles[0]["id"]
    if root is None:
        roots = await c.get("/rootfolder")
        if not roots:
            raise ToolError("No root folder found")
        root = roots[0]["path"]
    return profile_id, root


def register(mcp: MCPServer) -> None:
    # ------------------------------------------------------------------ common
    @tool(mcp)
    async def arr_config(instance: str | None = None) -> dict:
        """Quality profiles, root folders and tags of a Sonarr/Radarr instance (useful before adding)."""
        c = state.s().get(ARR, instance)
        profiles = await c.get("/qualityprofile")
        roots = await c.get("/rootfolder")
        tags = await c.get("/tag")
        return {
            "instance": c.cfg.name,
            "quality_profiles": [{"id": p["id"], "name": p["name"]} for p in profiles],
            "root_folders": [pick(r, ["id", "path", "freeSpace", "accessible"]) for r in roots],
            "tags": tags,
        }

    @tool(mcp)
    async def arr_queue(instance: str | None = None, page_size: int = 50) -> dict:
        """Download queue of a Sonarr/Radarr instance (status, progress, errors)."""
        c = state.s().get(ARR, instance)
        params = {"pageSize": page_size, "includeUnknownSeriesItems": "true", "includeUnknownMovieItems": "true"}
        if c.cfg.type == "sonarr":
            params["includeSeries"] = "true"
            params["includeEpisode"] = "true"
        else:
            params["includeMovie"] = "true"
        q = await c.get("/queue", params=params)
        items = []
        for r in q.get("records", []):
            item = pick(r, ["id", "title", "status", "trackedDownloadStatus", "trackedDownloadState",
                            "size", "sizeleft", "timeleft", "downloadClient", "downloadId", "protocol", "indexer"])
            item["quality"] = ((r.get("quality") or {}).get("quality") or {}).get("name")
            msgs = [m for sm in r.get("statusMessages") or [] for m in sm.get("messages") or []]
            if msgs or r.get("errorMessage"):
                item["errors"] = ([r["errorMessage"]] if r.get("errorMessage") else []) + msgs
            if r.get("series"):
                item["series"] = r["series"].get("title")
            if r.get("movie"):
                item["movie"] = r["movie"].get("title")
            items.append(item)
        return {"total": q.get("totalRecords"), "records": items}

    @tool(mcp)
    async def arr_queue_remove(
        queue_ids: list[int] | None = None,
        instance: str | None = None,
        download_ids: list[str] | None = None,
        remove_from_client: bool = True,
        blocklist: bool = False,
        skip_redownload: bool = False,
        confirm: bool = False,
    ) -> Any:
        """Remove items from the queue: download_ids for whole downloads (a season pack has one line per episode), or queue_ids.
        By default this also DELETES the torrent and its downloaded files, which stops seeding: remove_from_client=false only
        clears the lines, e.g. for downloads that are already imported. DESTRUCTIVE: confirm=true required."""
        c = state.s().get(ARR, instance)
        require_write(c)
        if bool(queue_ids) == bool(download_ids):
            raise ToolError("Give either queue_ids or download_ids.")
        rows = (await c.get("/queue", params={"pageSize": 5000, "includeUnknownSeriesItems": "true",
                                              "includeUnknownMovieItems": "true"})).get("records") or []
        wanted, key = set(queue_ids or download_ids or []), "id" if queue_ids else "downloadId"
        rows = [r for r in rows if r.get(key) in wanted]
        if missing := wanted - {r[key] for r in rows}:
            raise ToolError(f"Not in the queue (any more): {sorted(missing)}")
        queue_ids = [r["id"] for r in rows]
        titles = list(dict.fromkeys(r.get("title") for r in rows))
        if p := confirm_or_preview(confirm, "queue_remove", {"instance": c.cfg.name, "titles": titles, "lines": len(rows),
                                                             "remove_from_client": remove_from_client,
                                                             "blocklist": blocklist}):
            return p
        return await c.delete("/queue/bulk", json={"ids": queue_ids}, params={
            "removeFromClient": str(remove_from_client).lower(),
            "blocklist": str(blocklist).lower(),
            "skipRedownload": str(skip_redownload).lower(),
        })

    @tool(mcp)
    async def arr_calendar(instance: str | None = None, start: str | None = None, end: str | None = None) -> list:
        """Release calendar (ISO dates YYYY-MM-DD; default: today → +7 days)."""
        c = state.s().get(ARR, instance)
        start = start or date.today().isoformat()
        end = end or (date.today() + timedelta(days=7)).isoformat()
        params: dict[str, Any] = {"start": start, "end": end, "unmonitored": "false"}
        if c.cfg.type == "sonarr":
            params["includeSeries"] = "true"
            rows = await c.get("/calendar", params=params)
            return [{"series": (e.get("series") or {}).get("title"), "season": e.get("seasonNumber"),
                     "episode": e.get("episodeNumber"), "title": e.get("title"),
                     "airDateUtc": e.get("airDateUtc"), "hasFile": e.get("hasFile"),
                     "episodeId": e.get("id"), "seriesId": e.get("seriesId")} for e in rows]
        rows = await c.get("/calendar", params=params)
        return [pick(m, ["id", "title", "year", "inCinemas", "digitalRelease", "physicalRelease", "hasFile"]) for m in rows]

    @tool(mcp)
    async def arr_history(instance: str | None = None, page_size: int = 30, event_type: str | None = None,
                          series_id: int | None = None, episode_id: int | None = None, movie_id: int | None = None) -> list:
        """Recent history (grabs, imports, failures…). event_type e.g.: grabbed, downloadFolderImported, downloadFailed.
        With series_id, episode_id (Sonarr) or movie_id (Radarr): the past of this item only, to know where its file comes
        from and what it replaced. Renames are left out unless asked for with event_type=episodeFileRenamed/movieFileRenamed."""
        c = state.s().get(ARR, instance)
        if (movie_id and c.cfg.type == "sonarr") or ((series_id or episode_id) and c.cfg.type == "radarr"):
            raise ToolError("series_id and episode_id are for Sonarr, movie_id is for Radarr.")
        params: dict[str, Any] = {"pageSize": page_size, "sortKey": "date", "sortDirection": "descending"}
        if c.cfg.type == "sonarr":
            params["includeSeries"] = "true"
            params["includeEpisode"] = "true"
        else:
            params["includeMovie"] = "true"
        item = bool(series_id or episode_id or movie_id)
        if episode_id:
            records = (await c.get("/history", params={**params, "episodeId": episode_id, "pageSize": 200})).get("records", [])
        elif series_id:
            records = await c.get("/history/series", params={"seriesId": series_id, "includeEpisode": "true"})
        elif movie_id:
            records = await c.get("/history/movie", params={"movieId": movie_id})
        else:
            records = (await c.get("/history", params=params)).get("records", [])
        out = []
        for r in sorted(records, key=lambda r: r.get("date") or "", reverse=True) if item else records:
            if event_type and r.get("eventType") != event_type:
                continue
            if item and not event_type and str(r.get("eventType")).endswith("Renamed"):
                continue
            if item and len(out) >= page_size:
                break
            row = pick(r, ["id", "date", "eventType", "sourceTitle", "downloadId"])
            if item:  # reason: why a file was deleted; droppedPath: the downloaded file
                row |= {k: v for k, v in (r.get("data") or {}).items() if k in ("reason", "droppedPath", "indexer") and v}
            row["quality"] = ((r.get("quality") or {}).get("quality") or {}).get("name")
            if r.get("series"):
                row["series"] = r["series"].get("title")
            if r.get("episode"):
                row["episode"] = f"S{r['episode'].get('seasonNumber', 0):02}E{r['episode'].get('episodeNumber', 0):02}"
            if r.get("movie"):
                row["movie"] = r["movie"].get("title")
            out.append(row)
        return out

    @tool(mcp)
    async def arr_wanted(instance: str | None = None, kind: Literal["missing", "cutoff"] = "missing",
                         page_size: int = 50) -> Any:
        """Missing items or items below the quality cutoff of a Sonarr/Radarr instance."""
        c = state.s().get(ARR, instance)
        path = "/wanted/missing" if kind == "missing" else "/wanted/cutoff"
        params: dict[str, Any] = {"pageSize": page_size, "monitored": "true", "sortKey": "airDateUtc" if c.cfg.type == "sonarr" else "title"}
        if c.cfg.type == "sonarr":
            params["includeSeries"] = "true"
        try:
            w = await c.get(path, params=params)
        except ToolError:
            if c.cfg.type == "radarr" and kind == "missing":  # older Radarr versions
                movies = await c.get("/movie")
                miss = [_movie_summary(m) for m in movies if m.get("monitored") and not m.get("hasFile")]
                return {"total": len(miss), "records": miss[:page_size]}
            raise
        recs = []
        for r in w.get("records", []):
            if c.cfg.type == "sonarr":
                recs.append({"episodeId": r.get("id"), "seriesId": r.get("seriesId"),
                             "series": (r.get("series") or {}).get("title"),
                             "episode": f"S{r.get('seasonNumber', 0):02}E{r.get('episodeNumber', 0):02}",
                             "title": r.get("title"), "airDateUtc": r.get("airDateUtc")})
            else:
                recs.append(pick(r, ["id", "title", "year", "tmdbId"]))
        return {"total": w.get("totalRecords"), "records": recs}

    @tool(mcp)
    async def arr_command(name: str, instance: str | None = None, payload: dict | None = None) -> Any:
        """Run a Sonarr/Radarr command. E.g.: RssSync, RefreshSeries {seriesId}, RescanSeries,
        MissingEpisodeSearch, CutoffUnmetEpisodeSearch, RefreshMovie {movieIds}, MissingMoviesSearch,
        RenameFiles, Backup, ApplicationUpdate."""
        c = state.s().get(ARR, instance)
        require_write(c)
        res = await c.post("/command", json={"name": name, **(payload or {})})
        return pick(res, ["id", "name", "status", "queued", "message"]) if isinstance(res, dict) else res

    @tool(mcp)
    async def arr_release_search(instance: str | None = None, episode_id: int | None = None,
                                 movie_id: int | None = None, limit: int = 25) -> list:
        """Interactive release search (like the 'manual search' button). Provide episode_id (Sonarr) or movie_id (Radarr).
        `episodes` is what the release contains according to its name. other_episode=true: it is NOT the requested one,
        never grab it for this episode."""
        c = state.s().get(ARR, instance)
        params = {"episodeId": episode_id} if c.cfg.type == "sonarr" else {"movieId": movie_id}
        if not any(params.values()):
            raise ToolError("episode_id (Sonarr) or movie_id (Radarr) required")
        rels = await c.get("/release", params=params)
        wanted = None
        if c.cfg.type == "sonarr" and rels:
            e = await c.get(f"/episode/{episode_id}")
            wanted = (e.get("seasonNumber"), e.get("episodeNumber"))

        def content(r: dict) -> dict:
            season = r.get("mappedSeasonNumber", r.get("seasonNumber"))
            numbers = r.get("mappedEpisodeNumbers") or r.get("episodeNumbers") or []
            if wanted is None or season is None:
                return {}
            other = season != wanted[0] or bool(numbers and wanted[1] not in numbers)
            return {"episodes": f"S{season:02}" + "".join(f"E{n:02}" for n in numbers)} | ({"other_episode": True} if other else {})

        rels.sort(key=lambda r: ("other_episode" in content(r), not r.get("approved"), -(r.get("customFormatScore") or 0), -(r.get("seeders") or 0)))
        return [{
            "guid": r.get("guid"), "indexerId": r.get("indexerId"), "indexer": r.get("indexer"),
            "title": r.get("title"), **content(r), "size": r.get("size"), "seeders": r.get("seeders"),
            "quality": ((r.get("quality") or {}).get("quality") or {}).get("name"),
            "customFormatScore": r.get("customFormatScore"), "approved": r.get("approved"),
            "rejections": r.get("rejections"), "age": r.get("age"),
        } for r in rels[:limit]]

    @tool(mcp)
    async def arr_release_grab(guid: str, indexer_id: int, instance: str | None = None) -> Any:
        """Download a release found by arr_release_search."""
        c = state.s().get(ARR, instance)
        require_write(c)
        return await c.post("/release", json={"guid": guid, "indexerId": indexer_id})

    # ------------------------------------------------------------------ Sonarr
    @tool(mcp)
    async def sonarr_lookup(term: str, instance: str | None = None) -> list:
        """Search for a series to add (title, or 'tvdb:12345'). Indicates whether it is already present."""
        c = state.s().get("sonarr", instance)
        res = await c.get("/series/lookup", params={"term": term})
        return [{"title": s.get("title"), "year": s.get("year"), "tvdbId": s.get("tvdbId"),
                 "status": s.get("status"), "network": s.get("network"), "seasons": len(s.get("seasons") or []),
                 "alreadyAdded": bool(s.get("id")), "id": s.get("id"),
                 "overview": (s.get("overview") or "")[:200]} for s in res[:15]]

    @tool(mcp)
    async def sonarr_list_series(instance: str | None = None, search: str | None = None,
                                 only_missing: bool = False) -> list:
        """List the series of a Sonarr instance (optional text filter, or only incomplete ones)."""
        c = state.s().get("sonarr", instance)
        rows = [_series_summary(s) for s in await c.get("/series")]
        if search:
            rows = [r for r in rows if search.lower() in (r.get("title") or "").lower()]
        if only_missing:
            rows = [r for r in rows if r["episodes"].split("/")[0] != r["episodes"].split("/")[1]]
        return rows

    @tool(mcp)
    async def sonarr_get_series(series_id: int, instance: str | None = None) -> dict:
        """Details of a Sonarr series."""
        c = state.s().get("sonarr", instance)
        s = await c.get(f"/series/{series_id}")
        out = _series_summary(s)
        out["overview"] = s.get("overview")
        out["rootFolderPath"] = s.get("rootFolderPath")
        return out

    @tool(mcp)
    async def sonarr_add_series(
        tvdb_id: int,
        instance: str | None = None,
        quality_profile_id: int | None = None,
        root_folder: str | None = None,
        monitor: Literal["all", "future", "missing", "existing", "firstSeason", "lastSeason",
                         "pilot", "recent", "monitorSpecials", "none"] = "all",
        series_type: Literal["standard", "anime", "daily"] | None = None,
        season_folder: bool = True,
        tags: list[int] | None = None,
        search_now: bool = True,
    ) -> dict:
        """Add a series to Sonarr (default profile and root folder = the first ones of the instance;
        series_type defaults to 'anime' if the instance name contains 'anime')."""
        c = state.s().get("sonarr", instance)
        require_write(c)
        found = await c.get("/series/lookup", params={"term": f"tvdb:{tvdb_id}"})
        if not found:
            raise ToolError(f"No series found for tvdb:{tvdb_id}")
        s = found[0]
        if s.get("id"):
            return {"already_added": True, "series": _series_summary(s)}
        profile_id, root = await _defaults(c, quality_profile_id, root_folder)
        if series_type is None:
            series_type = "anime" if "anime" in c.cfg.name.lower() else "standard"
        body = {**s, "qualityProfileId": profile_id, "rootFolderPath": root, "monitored": monitor != "none",
                "seasonFolder": season_folder, "seriesType": series_type, "tags": tags or [],
                "addOptions": {"monitor": monitor, "searchForMissingEpisodes": search_now,
                               "searchForCutoffUnmetEpisodes": False}}
        created = await c.post("/series", json=body)
        return {"added": True, "series": _series_summary(created)}

    @tool(mcp)
    async def sonarr_update_series(
        series_id: int,
        instance: str | None = None,
        monitored: bool | None = None,
        quality_profile_id: int | None = None,
        series_type: Literal["standard", "anime", "daily"] | None = None,
        tags: list[int] | None = None,
        season_monitoring: dict[str, bool] | None = None,
        new_path: str | None = None,
        move_files: bool = False,
    ) -> dict:
        """Update a series: monitoring, profile, type, tags, per-season monitoring
        (e.g. {"1": false, "2": true}), path (move_files=true to move the files)."""
        c = state.s().get("sonarr", instance)
        require_write(c)
        s = await c.get(f"/series/{series_id}")
        if monitored is not None:
            s["monitored"] = monitored
        if quality_profile_id is not None:
            s["qualityProfileId"] = quality_profile_id
        if series_type is not None:
            s["seriesType"] = series_type
        if tags is not None:
            s["tags"] = tags
        if new_path is not None:
            s["path"] = new_path
        for season in s.get("seasons") or []:
            key = str(season.get("seasonNumber"))
            if season_monitoring and key in season_monitoring:
                season["monitored"] = season_monitoring[key]
        updated = await c.put(f"/series/{series_id}", json=s, params={"moveFiles": str(move_files).lower()})
        return _series_summary(updated)

    @tool(mcp)
    async def sonarr_delete_series(series_id: int, instance: str | None = None, delete_files: bool = False,
                                   add_import_exclusion: bool = False, confirm: bool = False) -> Any:
        """Delete a series from Sonarr (delete_files=true also erases the files from disk). DESTRUCTIVE: confirm=true required."""
        c = state.s().get("sonarr", instance)
        require_write(c)
        s = await c.get(f"/series/{series_id}")
        if p := confirm_or_preview(confirm, "delete_series", {**_series_summary(s), "instance": c.cfg.name,
                                                               "delete_files": delete_files}):
            return p
        return await c.delete(f"/series/{series_id}", params={
            "deleteFiles": str(delete_files).lower(), "addImportListExclusion": str(add_import_exclusion).lower()})

    @tool(mcp)
    async def sonarr_episodes(series_id: int, instance: str | None = None, season: int | None = None) -> list:
        """Episodes of a series (with episode id, file id, quality, audio and subtitle languages of the file).
        For one season, or a series of up to 100 episodes, also: minutes expected, and duration, size, release name and date
        of the file. Two files with the same duration, or a duration far from the expected one, reveal a wrong file."""
        c = state.s().get("sonarr", instance)
        eps = await c.get("/episode", params={"seriesId": series_id, "seasonNumber": season, "includeEpisodeFile": "true"})
        return [{"id": e.get("id"), "code": f"S{e.get('seasonNumber', 0):02}E{e.get('episodeNumber', 0):02}",
                 "title": e.get("title"), "airDate": e.get("airDate"), "monitored": e.get("monitored"),
                 "hasFile": e.get("hasFile"), "episodeFileId": e.get("episodeFileId") or None,
                 "quality": (((e.get("episodeFile") or {}).get("quality") or {}).get("quality") or {}).get("name"),
                 **(_file_languages(e["episodeFile"]) if e.get("episodeFile") else {}),
                 **(_file_origin(e) if e.get("episodeFile") and len(eps) <= 100 else {})}
                for e in eps]

    @tool(mcp)
    async def sonarr_set_episodes_monitored(episode_ids: list[int], monitored: bool, instance: str | None = None) -> Any:
        """Enable/disable monitoring of episodes."""
        c = state.s().get("sonarr", instance)
        require_write(c)
        return await c.put("/episode/monitor", json={"episodeIds": episode_ids, "monitored": monitored})

    @tool(mcp)
    async def sonarr_search(series_id: int, instance: str | None = None, season: int | None = None,
                            episode_ids: list[int] | None = None) -> Any:
        """Start an automatic search: whole series, one season, or specific episodes."""
        c = state.s().get("sonarr", instance)
        require_write(c)
        if episode_ids:
            body = {"name": "EpisodeSearch", "episodeIds": episode_ids}
        elif season is not None:
            body = {"name": "SeasonSearch", "seriesId": series_id, "seasonNumber": season}
        else:
            body = {"name": "SeriesSearch", "seriesId": series_id}
        res = await c.post("/command", json=body)
        return pick(res, ["id", "name", "status", "queued"])

    @tool(mcp)
    async def sonarr_delete_episode_files(episode_file_ids: list[int], instance: str | None = None,
                                          confirm: bool = False) -> Any:
        """Delete episode files from disk. DESTRUCTIVE: confirm=true required."""
        c = state.s().get("sonarr", instance)
        require_write(c)
        if p := confirm_or_preview(confirm, "delete_episode_files", {"instance": c.cfg.name, "ids": episode_file_ids}):
            return p
        return await c.delete("/episodefile/bulk", json={"episodeFileIds": episode_file_ids})

    # ------------------------------------------------------------------ Radarr
    @tool(mcp)
    async def radarr_lookup(term: str, instance: str | None = None) -> list:
        """Search for a movie to add (title, 'tmdb:603' or 'imdb:tt0133093'). Indicates whether it is already present."""
        c = state.s().get("radarr", instance)
        res = await c.get("/movie/lookup", params={"term": term})
        return [{"title": m.get("title"), "year": m.get("year"), "tmdbId": m.get("tmdbId"),
                 "imdbId": m.get("imdbId"), "alreadyAdded": bool(m.get("id")), "id": m.get("id"),
                 "overview": (m.get("overview") or "")[:200]} for m in res[:15]]

    @tool(mcp)
    async def radarr_list_movies(instance: str | None = None, search: str | None = None,
                                 only_missing: bool = False) -> list:
        """List the movies of a Radarr instance, with the audio and subtitle languages of their file
        (optional text filter, or only monitored missing ones)."""
        c = state.s().get("radarr", instance)
        rows = [_movie_summary(m) for m in await c.get("/movie")]
        if search:
            rows = [r for r in rows if search.lower() in (r.get("title") or "").lower()]
        if only_missing:
            rows = [r for r in rows if r.get("monitored") and not r.get("hasFile")]
        return rows

    @tool(mcp)
    async def radarr_get_movie(movie_id: int, instance: str | None = None) -> dict:
        """Details of a Radarr movie, including the existing file: quality, audio tracks (language, title such as
        VFF or VFQ, codec), subtitle languages, date added, release name."""
        c = state.s().get("radarr", instance)
        m = await c.get(f"/movie/{movie_id}")
        out = _movie_summary(m)
        out["overview"] = m.get("overview")
        if mf := m.get("movieFile"):
            out["file"] |= {"audio_tracks": _audio_tracks(mf), **pick(mf, ["dateAdded", "releaseGroup", "sceneName"])}
        return out

    @tool(mcp)
    async def radarr_add_movie(
        tmdb_id: int,
        instance: str | None = None,
        quality_profile_id: int | None = None,
        root_folder: str | None = None,
        minimum_availability: Literal["announced", "inCinemas", "released"] = "released",
        monitored: bool = True,
        tags: list[int] | None = None,
        search_now: bool = True,
    ) -> dict:
        """Add a movie to Radarr (default profile and root folder = the first ones of the instance)."""
        c = state.s().get("radarr", instance)
        require_write(c)
        found = await c.get("/movie/lookup", params={"term": f"tmdb:{tmdb_id}"})
        if not found:
            raise ToolError(f"No movie found for tmdb:{tmdb_id}")
        m = found[0]
        if m.get("id"):
            return {"already_added": True, "movie": _movie_summary(m)}
        profile_id, root = await _defaults(c, quality_profile_id, root_folder)
        body = {**m, "qualityProfileId": profile_id, "rootFolderPath": root, "monitored": monitored,
                "minimumAvailability": minimum_availability, "tags": tags or [],
                "addOptions": {"searchForMovie": search_now, "monitor": "movieOnly" if monitored else "none"}}
        created = await c.post("/movie", json=body)
        return {"added": True, "movie": _movie_summary(created)}

    @tool(mcp)
    async def radarr_update_movie(
        movie_id: int,
        instance: str | None = None,
        monitored: bool | None = None,
        quality_profile_id: int | None = None,
        minimum_availability: Literal["announced", "inCinemas", "released"] | None = None,
        tags: list[int] | None = None,
        new_path: str | None = None,
        move_files: bool = False,
    ) -> dict:
        """Update a movie: monitoring, profile, minimum availability, tags, path."""
        c = state.s().get("radarr", instance)
        require_write(c)
        m = await c.get(f"/movie/{movie_id}")
        for key, val in (("monitored", monitored), ("qualityProfileId", quality_profile_id),
                         ("minimumAvailability", minimum_availability), ("tags", tags), ("path", new_path)):
            if val is not None:
                m[key] = val
        updated = await c.put(f"/movie/{movie_id}", json=m, params={"moveFiles": str(move_files).lower()})
        return _movie_summary(updated)

    @tool(mcp)
    async def radarr_delete_movie(movie_id: int, instance: str | None = None, delete_files: bool = False,
                                  add_import_exclusion: bool = False, confirm: bool = False) -> Any:
        """Delete a movie from Radarr (delete_files=true also erases the file). DESTRUCTIVE: confirm=true required."""
        c = state.s().get("radarr", instance)
        require_write(c)
        m = await c.get(f"/movie/{movie_id}")
        if p := confirm_or_preview(confirm, "delete_movie", {**_movie_summary(m), "instance": c.cfg.name,
                                                              "delete_files": delete_files}):
            return p
        return await c.delete(f"/movie/{movie_id}", params={
            "deleteFiles": str(delete_files).lower(), "addImportExclusion": str(add_import_exclusion).lower()})

    @tool(mcp)
    async def radarr_search(movie_ids: list[int], instance: str | None = None) -> Any:
        """Start an automatic search for one or more movies."""
        c = state.s().get("radarr", instance)
        require_write(c)
        res = await c.post("/command", json={"name": "MoviesSearch", "movieIds": movie_ids})
        return pick(res, ["id", "name", "status", "queued"])

    @tool(mcp)
    async def radarr_delete_movie_file(movie_file_id: int, instance: str | None = None, confirm: bool = False) -> Any:
        """Delete a movie's file from disk (the movie stays in Radarr). DESTRUCTIVE: confirm=true required."""
        c = state.s().get("radarr", instance)
        require_write(c)
        if p := confirm_or_preview(confirm, "delete_movie_file", {"instance": c.cfg.name, "movie_file_id": movie_file_id}):
            return p
        return await c.delete(f"/moviefile/{movie_file_id}")
