"""Tautulli: Plex watch statistics."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from ..client import ServiceClient, pick, tool
from ..state import state


async def command(c: ServiceClient, cmd: str, **params: Any) -> Any:
    res = (await c.get("/v2", params={"cmd": cmd, **params})).get("response") or {}
    if res.get("result") != "success":
        raise ToolError(f"[{c.cfg.name}] Tautulli: {res.get('message') or 'unexpected answer'}")
    return res.get("data")


def _date(ts: Any) -> str | None:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else None


def register(mcp: MCPServer) -> None:
    @tool(mcp)
    async def tautulli_stats(days: int = 30, by: Literal["plays", "duration"] = "plays", count: int = 10,
                             user_id: int | None = None, instance: str | None = None) -> dict:
        """Rankings over the last `days` days: most watched and most popular movies/shows, users, platforms,
        libraries, peak concurrent streams. total_duration is in seconds."""
        c = state.s().get("tautulli", instance)
        stats = await command(c, "get_home_stats", time_range=days, stats_type=by, stats_count=count, user_id=user_id)
        keys = ["title", "year", "friendly_name", "user_id", "platform", "section_name", "rating_key",
                "total_plays", "total_duration", "users_watched", "count"]
        return {s["stat_id"]: [{k: v for k, v in pick(r, keys).items() if v not in ("", None)}
                               for r in s.get("rows") or []] for s in stats or []}

    @tool(mcp)
    async def tautulli_history(user: str | None = None, search: str | None = None, after: str | None = None,
                               before: str | None = None, media_type: Literal["movie", "episode", "track", "live"] | None = None,
                               limit: int = 25, offset: int = 0, instance: str | None = None) -> dict:
        """Who watched what, and when. Filters: user (username), search (title), after/before (YYYY-MM-DD).
        play_duration is in seconds."""
        c = state.s().get("tautulli", instance)
        res = await command(c, "get_history", user=user, search=search, after=after, before=before,
                            media_type=media_type, length=limit, start=offset, order_column="date", order_dir="desc")
        keys = ["friendly_name", "full_title", "media_type", "play_duration", "percent_complete", "platform",
                "player", "transcode_decision", "rating_key"]
        return {"total": res.get("recordsFiltered"), "watch_time": res.get("filter_duration"),
                "items": [{"date": _date(r.get("date")), **pick(r, keys)} for r in res.get("data") or []]}

    @tool(mcp)
    async def tautulli_users(instance: str | None = None, limit: int = 100) -> list:
        """Plex users with their number of plays, total watch time (seconds) and last activity."""
        c = state.s().get("tautulli", instance)
        res = await command(c, "get_users_table", length=limit, order_column="last_seen", order_dir="desc")
        return [{"last_seen": _date(r.get("last_seen")),
                 **pick(r, ["friendly_name", "username", "user_id", "plays", "duration", "last_played"])}
                for r in res.get("data") or []]

    @tool(mcp)
    async def tautulli_library_usage(section_id: str, sort: Literal["play_count", "last_played", "file_size", "added_at"] = "play_count",
                                     descending: bool = False, never_played: bool = False, limit: int = 50,
                                     offset: int = 0, instance: str | None = None) -> dict:
        """Items of a library with plays, last play and size (GB), least watched first by default.
        never_played=true keeps the unwatched ones of the page: useful to find what could be deleted."""
        c = state.s().get("tautulli", instance)
        res = await command(c, "get_library_media_info", section_id=section_id, order_column=sort,
                            order_dir="desc" if descending else "asc", length=limit, start=offset)
        rows = [r for r in res.get("data") or [] if not (never_played and r.get("play_count"))]
        return {"total": res.get("recordsFiltered"), "offset": offset, "items": [
            {**pick(r, ["title", "year", "rating_key"]), "play_count": r.get("play_count") or 0,
             "last_played": _date(r.get("last_played")), "added_at": _date(r.get("added_at")),
             "size_gb": round(int(r.get("file_size") or 0) / 1e9, 1)} for r in rows]}
