"""Test de fumée en LECTURE SEULE contre les vrais services.

Usage : python scripts/smoke_readonly.py config.yaml [instance ...]
N'appelle que des outils de lecture : aucune création, modification ni suppression.
"""

import asyncio
import json
import sys

from plex_stack_mcp.client import Stack
from plex_stack_mcp.config import load_config
from plex_stack_mcp.server import build_server

READ_TOOLS = {
    "sonarr": [("arr_config", {}), ("sonarr_list_series", {}), ("arr_queue", {"page_size": 5}),
               ("arr_calendar", {}), ("arr_history", {"page_size": 5}), ("arr_wanted", {"page_size": 5}),
               ("sonarr_lookup", {"term": "frieren"})],
    "radarr": [("arr_config", {}), ("radarr_list_movies", {}), ("arr_queue", {"page_size": 5}),
               ("arr_calendar", {}), ("arr_history", {"page_size": 5}), ("arr_wanted", {"page_size": 5}),
               ("radarr_lookup", {"term": "dune"})],
    "prowlarr": [("prowlarr_indexers", {}), ("prowlarr_applications", {})],
    "qbittorrent": [("qbit_transfer", {}), ("qbit_categories", {}), ("qbit_list", {"limit": 5})],
    "plex": [("plex_libraries", {}), ("plex_recently_added", {"limit": 3}), ("plex_sessions", {}),
             ("plex_search", {"query": "dune", "limit": 3})],
    "seerr": [("seerr_requests", {"take": 3}), ("seerr_search", {"query": "dune"})],
    "wizarr": [("wizarr_status", {}), ("wizarr_invitations", {"status": "pending"})],
}


async def main() -> None:
    stack = Stack(load_config(sys.argv[1]))
    mcp = build_server(stack)
    only = set(sys.argv[2:])
    print(await mcp._tool_manager.call_tool("stack_health", {}, convert_result=False))
    for name, client in stack.clients.items():
        if only and name not in only:
            continue
        for tool, args in READ_TOOLS[client.cfg.type]:
            args = {**args, "instance": name}
            try:
                res = await mcp._tool_manager.call_tool(tool, args, convert_result=False)
                size = len(json.loads(res)) if res.startswith("[") else "-"
                print(f"OK   {name:14} {tool:22} items={size}")
            except Exception as e:  # noqa: BLE001
                print(f"ERR  {name:14} {tool:22} {str(e)[:300]}")
    await stack.aclose()


if __name__ == "__main__":
    asyncio.run(main())
