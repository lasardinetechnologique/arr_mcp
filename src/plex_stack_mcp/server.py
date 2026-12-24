"""Entry point of the plex-stack MCP server."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from contextlib import asynccontextmanager
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from .client import Stack, confirm_or_preview, require_write, tool
from .config import load_config
from .services import arr, bulk, docker, imports, plex, prowlarr, qbittorrent, query, scrutiny, seerr, tautulli, wizarr
from .state import state

INSTRUCTIONS = """\
Control of the Plex stack: Sonarr, Radarr, Prowlarr, qBittorrent, Plex, Seerr, Wizarr,
Tautulli (watch statistics), Scrutiny (disk health) and the stack's Docker containers.
- Start with `stack_instances` to learn the instance names (e.g. sonarr, sonarr_anime,
  radarr, radarr_remux). The `instance` parameter is required whenever a type has several instances.
- Destructive tools (deleting series/movies/files/torrents/users/requests)
  return a preview first; only re-run them with confirm=true after the user explicitly agrees.
- Plex posters: to fix, change or replace the image of a movie or show, find the ratingKey with plex_search, then call
  plex_find_poster. Never pick a poster yourself from plex_view_posters. The other artwork tools are for an image that the user
  gave or explicitly chose, and for backgrounds, seasons, episodes and collections.
  Always tell the user whether poster.jpg was saved in the movie folder, and why if it was not.
- Blocked imports: arr_import_check says what each file really contains and why it was refused; explain it, then
  arr_import_files. Prefer another release over importing a file with real problems.
- Which file is better: only the `verdict` of arr_import_check counts, it follows the quality profile and the custom format
  score of Sonarr/Radarr. Never judge by the bitrate, size, codec or source, and never use the score shown by the /queue
  route: it is often 0 there while the real one is high.
- A file that does not contain the right episode or movie (often a release misnamed by its uploader): compare durations with
  sonarr_episodes, then find where the file comes from and what it replaced with arr_history (series_id, episode_id or
  movie_id). The previous, good download may still be in the torrent client: import it again (arr_import_files) rather than
  downloading. Otherwise grab another release, checking that it is the right episode and not the same bad one.
- Questions about many items (how many, which ones, missing, duplicates, comparisons between services or with the files on
  disk): use `stack_query`, a single SQL query over whole lists, instead of listing or checking items one by one.
- To change many items (posters, searches...): select them with `stack_query`, then `bulk_run`: one confirmation for all.
- `stack_raw_api` gives access to any API route not covered by a dedicated tool.
"""

OWNER_RULES = """
Rules set by the owner of this server:
{rules}

Before you act, check whether these rules cover the request. They take precedence over the notes above and over your habits.
An order of preference (1. 2. 3.) lists alternatives, not steps: use the first means that is available and able to do it, and
only that one. Move on to the next only if it returned an error or cannot do it, and say so in your answer. Once one has
accepted the request, never do it again with another, even if the result is not visible there yet: services take time to
pass it on, so report it as under way. Only an explicit instruction of the user ("directly in...") overrides these rules.
They never remove a confirmation.
"""


def build_server(stack: Stack | None = None) -> MCPServer:
    @asynccontextmanager
    async def lifespan(_app: MCPServer):
        # Runs for EVERY MCP session (one in stdio, several in HTTP): the Stack is shared
        # and lives as long as the process; do not close it here, or the end of one session
        # would break the others.
        if state.stack is None:
            state.stack = stack or Stack(load_config())
        yield

    if stack is not None:
        state.stack = stack
    # house rules of this installation, e.g. how posters must look
    extra = os.environ.get("MCP_EXTRA_INSTRUCTIONS", "").strip()
    instructions = INSTRUCTIONS + OWNER_RULES.format(rules=extra.replace("\\n", "\n")) if extra else INSTRUCTIONS
    mcp = MCPServer("plex-stack", instructions=instructions, version=__version__, lifespan=lifespan)

    @tool(mcp)
    async def stack_instances() -> list:
        """List the configured instances (name, type, URL, read-only flag)."""
        return [{"name": c.cfg.name, "type": c.cfg.type, "url": c.cfg.url, "read_only": c.cfg.read_only}
                for c in state.s().clients.values()]

    @tool(mcp)
    async def stack_health() -> list:
        """Check that each service responds through the reverse proxy (and return its version)."""
        probes = {"sonarr": "/system/status", "radarr": "/system/status", "prowlarr": "/system/status",
                  "qbittorrent": "/app/version", "plex": "/identity", "seerr": "/status", "wizarr": "/version",
                  "scrutiny": "/health", "docker": "/version"}

        async def probe(c):
            try:
                if c.cfg.type == "tautulli":
                    res = {"version": (await tautulli.command(c, "get_tautulli_info")).get("tautulli_version")}
                else:
                    res = await c.get(probes[c.cfg.type])
                if isinstance(res, dict):
                    res = res.get("MediaContainer", res)
                    version = res.get("version") or res.get("Version") or res.get("text")
                else:
                    version = None
                return {"instance": c.cfg.name, "ok": True, "version": version}
            except ToolError as e:
                return {"instance": c.cfg.name, "ok": False, "error": str(e)[:300]}

        return list(await asyncio.gather(*(probe(c) for c in state.s().clients.values())))

    @tool(mcp)
    async def stack_raw_api(
        instance: str,
        method: Literal["GET", "POST", "PUT", "DELETE"],
        path: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        form: dict[str, Any] | None = None,
        confirm: bool = False,
    ) -> Any:
        """Raw call to an instance's API. `path` is relative to the service's API prefix
        (/api/v3 Sonarr/Radarr, /api/v1 Prowlarr/Seerr, /api Wizarr, /api/v2 qBittorrent, /api Tautulli/Scrutiny, Plex root).
        E.g.: instance=sonarr_anime, GET /system/status. POST/PUT require write access; DELETE requires confirm=true."""
        c = state.s().raw(instance, params)
        if method != "GET":
            require_write(c)
        if method == "DELETE" and (p := confirm_or_preview(confirm, "raw_delete", {"instance": instance, "path": path,
                                                                                   "params": params})):
            return p
        return await c.request(method, path, params=params, json=json_body, data=form)

    for module in (arr, imports, prowlarr, qbittorrent, plex, seerr, wizarr, tautulli, scrutiny, docker, query, bulk):
        module.register(mcp)
    return mcp


def main() -> None:
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="MCP server for the Plex stack")
    parser.add_argument("--config", help="Path to a YAML config (otherwise $PLEX_STACK_INSTANCES, then $PLEX_STACK_CONFIG or ./config.yaml)")
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--check", action="store_true", help="Check the config and connectivity, then exit")
    parser.add_argument("--allowed-host", action="append", default=None,
                        help="Public hostname accepted in the Host header (repeatable; default: $MCP_ALLOWED_HOSTS)")
    parser.add_argument("--no-auth", action="store_true",
                        help="HTTP mode without an access key (not recommended, only behind an authenticating proxy)")
    parser.add_argument("--generate-token", action="store_true", help="Print a new MCP access key and exit")
    args = parser.parse_args()

    if args.generate_token:
        from .http_app import generate_token
        print(generate_token())
        return

    try:
        config = load_config(args.config)
    except Exception as e:  # readable message in the MCP client logs
        print(f"[plex-stack-mcp] invalid configuration: {e}", file=sys.stderr)
        sys.exit(1)

    if args.check:
        async def check() -> None:
            stack = Stack(config)
            state.stack = stack
            mcp = build_server(stack)
            res = await mcp.call_tool("stack_health", {})
            print(res.content[0].text)
            await stack.aclose()
        asyncio.run(check())
        return

    mcp = build_server(Stack(config))
    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return
    if args.transport == "sse":
        mcp.run(transport="sse", host=args.host, port=args.port)
        return

    import uvicorn

    from .http_app import build_http_app, tokens_from_env

    tokens = tokens_from_env()
    if not tokens and not args.no_auth:
        print("[plex-stack-mcp] HTTP mode: set MCP_AUTH_TOKEN (generate one with --generate-token), "
              "or pass --no-auth if you know what you are doing.", file=sys.stderr)
        sys.exit(1)
    hosts = args.allowed_host or [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    app = build_http_app(mcp, tokens, hosts)
    print(f"[plex-stack-mcp] streamable-http on http://{args.host}:{args.port}/mcp "
          f"(auth: {'key' if tokens else 'NONE'}, hosts: {hosts or 'all'})", file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=True, forwarded_allow_ips="*",
                log_level="warning")


if __name__ == "__main__":
    main()
