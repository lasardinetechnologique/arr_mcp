"""Point d'entrée du serveur MCP plex-stack."""

from __future__ import annotations

import argparse
import asyncio
import sys
from contextlib import asynccontextmanager
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from .client import Stack, confirm_or_preview, require_write, tool
from .config import load_config
from .services import arr, plex, prowlarr, qbittorrent, seerr, wizarr
from .state import state

INSTRUCTIONS = """\
Pilotage de la stack Plex : Sonarr, Radarr, Prowlarr, qBittorrent, Plex, Seerr, Wizarr.
- Commence par `stack_instances` pour connaître les noms d'instances (ex. sonarr, sonarr_anime,
  radarr, radarr_remux). Le paramètre `instance` est obligatoire dès qu'un type a plusieurs instances.
- Les outils destructeurs (suppression de séries/films/fichiers/torrents/utilisateurs/demandes)
  renvoient d'abord un aperçu ; ne les relance avec confirm=true qu'après accord explicite de l'utilisateur.
- Affiches Plex : trouve le ratingKey avec plex_search, puis plex_set_artwork_from_url ou
  plex_upload_artwork_file (verrouillage automatique).
- `stack_raw_api` donne accès à n'importe quelle route d'API non couverte par un outil dédié.
"""


def build_server(stack: Stack | None = None) -> FastMCP:
    @asynccontextmanager
    async def lifespan(_app: FastMCP):
        # Exécuté à CHAQUE session MCP (une seule en stdio, plusieurs en HTTP) : la Stack est partagée
        # et vit aussi longtemps que le processus ; ne pas la fermer ici, sinon la fin d'une session
        # casserait les autres.
        if state.stack is None:
            state.stack = stack or Stack(load_config())
        yield

    if stack is not None:
        state.stack = stack
    mcp = FastMCP("plex-stack", instructions=INSTRUCTIONS, lifespan=lifespan)

    @tool(mcp)
    async def stack_instances() -> list:
        """Liste les instances configurées (nom, type, URL, lecture seule)."""
        return [{"name": c.cfg.name, "type": c.cfg.type, "url": c.cfg.url, "read_only": c.cfg.read_only}
                for c in state.s().clients.values()]

    @tool(mcp)
    async def stack_health() -> list:
        """Vérifie que chaque service répond à travers le reverse proxy (et renvoie sa version)."""
        probes = {"sonarr": "/system/status", "radarr": "/system/status", "prowlarr": "/system/status",
                  "qbittorrent": "/app/version", "plex": "/identity", "seerr": "/status", "wizarr": "/version"}

        async def probe(c):
            try:
                res = await c.get(probes[c.cfg.type])
                if isinstance(res, dict):
                    res = res.get("MediaContainer", res)
                    version = res.get("version") or res.get("text")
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
        """Appel brut à l'API d'une instance. `path` est relatif au préfixe d'API du service
        (/api/v3 Sonarr/Radarr, /api/v1 Prowlarr/Seerr, /api Wizarr, /api/v2 qBittorrent, racine Plex).
        Ex. : instance=sonarr_anime, GET /system/status. POST/PUT nécessitent l'écriture ; DELETE exige confirm=true."""
        stack = state.s()
        if instance not in stack.clients:
            raise ToolError(f"Instance inconnue '{instance}'. Disponibles : {sorted(stack.clients)}")
        c = stack.clients[instance]
        if method != "GET":
            require_write(c)
        if method == "DELETE" and (p := confirm_or_preview(confirm, "raw_delete", {"instance": instance, "path": path,
                                                                                   "params": params})):
            return p
        return await c.request(method, path, params=params, json=json_body, data=form)

    for module in (arr, prowlarr, qbittorrent, plex, seerr, wizarr):
        module.register(mcp)
    return mcp


def main() -> None:
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="Serveur MCP pour la stack Plex")
    parser.add_argument("--config", help="Chemin du config.yaml (sinon $PLEX_STACK_CONFIG ou ./config.yaml)")
    parser.add_argument("--transport", choices=["stdio", "streamable-http", "sse"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--check", action="store_true", help="Vérifie la config et la connectivité puis quitte")
    parser.add_argument("--allowed-host", action="append", default=None,
                        help="Nom d'hôte public accepté dans l'en-tête Host (répétable ; défaut : $MCP_ALLOWED_HOSTS)")
    parser.add_argument("--no-auth", action="store_true",
                        help="Mode HTTP sans clé d'accès (déconseillé, uniquement derrière un proxy authentifiant)")
    parser.add_argument("--generate-token", action="store_true", help="Affiche une nouvelle clé d'accès MCP et quitte")
    args = parser.parse_args()

    if args.generate_token:
        from .http_app import generate_token
        print(generate_token())
        return

    try:
        config = load_config(args.config)
    except Exception as e:  # message lisible dans les logs du client MCP
        print(f"[plex-stack-mcp] configuration invalide : {e}", file=sys.stderr)
        sys.exit(1)

    if args.check:
        async def check() -> None:
            stack = Stack(config)
            state.stack = stack
            mcp = build_server(stack)
            res = await mcp.call_tool("stack_health", {})
            print(res[1]["result"] if isinstance(res, tuple) else res)
            await stack.aclose()
        asyncio.run(check())
        return

    mcp = build_server(Stack(config))
    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return
    if args.transport == "sse":
        mcp.settings.host = args.host
        mcp.settings.port = args.port
        mcp.run(transport="sse")
        return

    import os

    import uvicorn

    from .http_app import build_http_app, tokens_from_env

    tokens = tokens_from_env()
    if not tokens and not args.no_auth:
        print("[plex-stack-mcp] mode HTTP : définis MCP_AUTH_TOKEN (génère-en une avec --generate-token), "
              "ou passe --no-auth en connaissance de cause.", file=sys.stderr)
        sys.exit(1)
    hosts = args.allowed_host or [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    app = build_http_app(mcp, tokens, hosts)
    print(f"[plex-stack-mcp] streamable-http sur http://{args.host}:{args.port}/mcp "
          f"(auth : {'clé' if tokens else 'AUCUNE'}, hôtes : {hosts or 'tous'})", file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=True, forwarded_allow_ips="*",
                log_level="warning")


if __name__ == "__main__":
    main()
