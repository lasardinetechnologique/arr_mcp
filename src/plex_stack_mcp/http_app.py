"""Mode HTTP (conteneur) : authentification par clé d'accès + route de santé."""

from __future__ import annotations

import hmac
import os
import secrets
from urllib.parse import parse_qs

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

PUBLIC_PATHS = {"/healthz"}


class TokenAuth:
    """Middleware ASGI : exige `Authorization: Bearer <clé>` (ou `?key=<clé>` pour les clients
    qui ne savent pas envoyer d'en-tête, comme les connecteurs personnalisés de claude.ai)."""

    def __init__(self, app, tokens: list[str]):
        self.app = app
        self.tokens = [t.encode() for t in tokens if t]

    def _ok(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        c = candidate.encode()
        return any(hmac.compare_digest(c, t) for t in self.tokens)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in PUBLIC_PATHS:
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else None
        query_key = (parse_qs(scope.get("query_string", b"").decode()).get("key") or [None])[0]
        if self._ok(bearer) or self._ok(query_key):
            return await self.app(scope, receive, send)
        resp = JSONResponse({"error": "unauthorized", "message": "Clé d'accès MCP manquante ou invalide."},
                            status_code=401, headers={"WWW-Authenticate": 'Bearer realm="plex-stack-mcp"'})
        await resp(scope, receive, send)


def build_http_app(mcp: FastMCP, tokens: list[str], allowed_hosts: list[str] | None = None):
    """Application ASGI du mode streamable-http, protégée par TokenAuth si des clés sont fournies.

    `allowed_hosts` : valeurs d'en-tête Host acceptées (ex. mcp.mondomaine.fr). Vide = pas de contrôle du Host
    (la protection anti-DNS-rebinding n'a d'intérêt que pour un serveur sans authentification sur localhost).
    """
    if allowed_hosts:
        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=[f"https://{h}" for h in allowed_hosts] + [f"http://{h}" for h in allowed_hosts],
        )
    else:
        mcp.settings.transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)

    async def healthz(_request: Request):
        return PlainTextResponse("ok")

    mcp.custom_route("/healthz", methods=["GET"])(healthz)
    app = mcp.streamable_http_app()
    return TokenAuth(app, tokens) if tokens else app


def tokens_from_env() -> list[str]:
    """MCP_AUTH_TOKEN (une ou plusieurs clés séparées par des virgules) ou MCP_AUTH_TOKEN_FILE (secret Docker)."""
    raw = os.environ.get("MCP_AUTH_TOKEN", "")
    path = os.environ.get("MCP_AUTH_TOKEN_FILE")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            raw = f"{raw},{f.read()}"
    return [t.strip() for t in raw.split(",") if t.strip()]


def generate_token() -> str:
    return secrets.token_urlsafe(32)
