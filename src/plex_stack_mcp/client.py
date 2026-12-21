"""Clients HTTP par instance (authentification propre à chaque service + reverse proxy)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from mcp.server.fastmcp.exceptions import ToolError

from .config import Config, InstanceConfig

API_PREFIX = {
    "sonarr": "/api/v3",
    "radarr": "/api/v3",
    "prowlarr": "/api/v1",
    "seerr": "/api/v1",
    "wizarr": "/api",
    "qbittorrent": "/api/v2",
    "plex": "",
}


class ServiceClient:
    def __init__(self, cfg: InstanceConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        headers = {"User-Agent": "plex-stack-mcp", **cfg.headers}
        if cfg.type in ("sonarr", "radarr", "prowlarr", "seerr"):
            headers["X-Api-Key"] = cfg.api_key or ""
        elif cfg.type == "wizarr":
            headers["X-API-Key"] = cfg.api_key or ""
        elif cfg.type == "plex":
            headers["X-Plex-Token"] = cfg.token or ""
            headers["Accept"] = "application/json"
            headers["X-Plex-Client-Identifier"] = "plex-stack-mcp"
            headers["X-Plex-Product"] = "plex-stack-mcp"
        elif cfg.type == "qbittorrent":
            # qBittorrent vérifie Referer/Origin derrière un proxy (protection CSRF)
            headers["Referer"] = cfg.url
            headers["Origin"] = cfg.url
        self.http = httpx.AsyncClient(
            base_url=cfg.url + API_PREFIX[cfg.type],
            headers=headers,
            auth=httpx.BasicAuth(*cfg.basic_auth) if cfg.basic_auth else None,
            verify=cfg.verify_ssl,
            timeout=cfg.timeout,
            follow_redirects=True,
            transport=transport,
        )
        self._qbit_logged_in = False
        self._login_lock = asyncio.Lock()

    async def _qbit_login(self) -> None:
        async with self._login_lock:
            if self._qbit_logged_in:
                return
            if not self.cfg.username:
                # Auth contournée (whitelist IP / localhost) : rien à faire
                self._qbit_logged_in = True
                return
            r = await self.http.post(
                "/auth/login",
                data={"username": self.cfg.username, "password": self.cfg.password or ""},
            )
            if r.status_code != 200 or r.text.strip() != "Ok.":
                raise ToolError(f"[{self.cfg.name}] échec de connexion qBittorrent : {r.status_code} {r.text[:200]}")
            self._qbit_logged_in = True

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        json: Any = None,
        data: dict[str, Any] | None = None,
        files: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        raw: bool = False,
    ) -> Any:
        if not path.startswith("/"):
            path = "/" + path
        if isinstance(params, dict):
            params = {k: v for k, v in params.items() if v is not None}
        if self.cfg.type == "qbittorrent":
            await self._qbit_login()
        for attempt in (1, 2):
            try:
                r = await self.http.request(
                    method.upper(), path, params=params, json=json, data=data,
                    files=files, content=content, headers=headers,
                )
            except httpx.HTTPError as e:
                raise ToolError(f"[{self.cfg.name}] erreur réseau sur {method} {path} : {e!r}") from e
            if self.cfg.type == "qbittorrent" and r.status_code == 403 and attempt == 1:
                self._qbit_logged_in = False  # session expirée
                await self._qbit_login()
                continue
            break
        if r.status_code >= 400:
            raise ToolError(
                f"[{self.cfg.name}] HTTP {r.status_code} sur {method.upper()} {path} : {r.text[:500]}"
            )
        if raw:
            return r
        if not r.content:
            return {"ok": True, "status": r.status_code}
        ctype = r.headers.get("content-type", "")
        if "json" in ctype:
            return r.json()
        return {"ok": True, "status": r.status_code, "text": r.text[:2000]}

    async def get(self, path: str, **kw: Any) -> Any:
        return await self.request("GET", path, **kw)

    async def post(self, path: str, **kw: Any) -> Any:
        return await self.request("POST", path, **kw)

    async def put(self, path: str, **kw: Any) -> Any:
        return await self.request("PUT", path, **kw)

    async def delete(self, path: str, **kw: Any) -> Any:
        return await self.request("DELETE", path, **kw)

    async def aclose(self) -> None:
        await self.http.aclose()


class Stack:
    """Registre des clients ; résout le paramètre `instance` des outils."""

    def __init__(self, config: Config, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self.clients = {n: ServiceClient(c, transport) for n, c in config.instances.items()}

    def get(self, type_: str | tuple[str, ...], instance: str | None) -> ServiceClient:
        types = (type_,) if isinstance(type_, str) else type_
        if instance:
            client = self.clients.get(instance)
            if client is None:
                raise ToolError(f"Instance inconnue '{instance}'. Disponibles : {sorted(self.clients)}")
            if client.cfg.type not in types:
                raise ToolError(f"L'instance '{instance}' est de type {client.cfg.type}, attendu : {'/'.join(types)}")
            return client
        candidates = [c for c in self.clients.values() if c.cfg.type in types]
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            raise ToolError(f"Aucune instance de type {'/'.join(types)} configurée.")
        raise ToolError(
            f"Plusieurs instances {'/'.join(types)} : précise `instance` parmi "
            f"{sorted(c.cfg.name for c in candidates)}"
        )

    async def aclose(self) -> None:
        await asyncio.gather(*(c.aclose() for c in self.clients.values()))


def require_write(client: ServiceClient) -> None:
    if client.cfg.read_only:
        raise ToolError(f"L'instance '{client.cfg.name}' est configurée en lecture seule (read_only: true).")


def confirm_or_preview(confirm: bool, action: str, details: Any = None) -> dict | None:
    """Les actions destructrices exigent confirm=True ; sinon on renvoie un aperçu."""
    if confirm:
        return None
    return {
        "dry_run": True,
        "action": action,
        "details": details,
        "message": "Action destructrice NON exécutée. Relance avec confirm=true après validation par l'utilisateur.",
    }


def pick(obj: dict, keys: list[str]) -> dict:
    return {k: obj.get(k) for k in keys if k in obj}


def tool(mcp):
    """Comme @mcp.tool(), mais renvoie toujours un seul bloc JSON compact (lisible et économe en tokens)."""
    import functools
    import inspect
    import json as _json
    import typing

    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            res = await fn(*args, **kwargs)
            return _json.dumps(res, ensure_ascii=False, separators=(",", ":"), default=str)

        # Résout les annotations dans le module d'origine (from __future__ import annotations)
        hints = typing.get_type_hints(fn)
        sig = inspect.signature(fn)
        params = [p.replace(annotation=hints.get(p.name, p.annotation)) for p in sig.parameters.values()]
        wrapper.__signature__ = sig.replace(parameters=params, return_annotation=str)
        wrapper.__annotations__ = {**{k: v for k, v in hints.items() if k != "return"}, "return": str}
        mcp.tool()(wrapper)
        return fn  # la fonction d'origine reste appelable en Python

    return deco
