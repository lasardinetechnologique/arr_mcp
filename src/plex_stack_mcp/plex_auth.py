"""Sign in with Plex (PIN flow): gets a token without asking the user to look for one.

The token is stored in $MCP_DATA_DIR and never returned by a tool nor logged.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx
from mcp.server.mcpserver.exceptions import ToolError

if TYPE_CHECKING:
    from .client import ServiceClient

PINS_URL = "https://plex.tv/api/v2/pins"
PRODUCT = "plex-stack-mcp"


class PlexAuth:
    """Stored credentials and pending sign-in of one Plex instance."""

    def __init__(self, name: str, transport: httpx.AsyncBaseTransport | None = None):
        self.path = Path(os.environ.get("MCP_DATA_DIR") or "data") / f"plex-{name}.json"
        self._transport = transport
        self._pin: dict[str, Any] | None = None
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            saved = {}
        self.token: str | None = saved.get("token")
        # Plex expects one stable identifier per installation
        self.client_id: str = saved.get("client_id") or str(uuid.uuid4())

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"client_id": self.client_id, "token": self.token}, f)
        tmp.replace(self.path)

    async def _plex_tv(self, method: str, url: str, **kw: Any) -> httpx.Response:
        # separate client: the instance's proxy credentials and headers must not reach plex.tv
        headers = {"Accept": "application/json", "X-Plex-Product": PRODUCT,
                   "X-Plex-Client-Identifier": self.client_id}
        try:
            async with httpx.AsyncClient(headers=headers, timeout=20, transport=self._transport) as http:
                return await http.request(method, url, **kw)
        except httpx.HTTPError as e:
            raise ToolError(f"Cannot reach plex.tv: {e!r}") from e

    async def _start(self) -> dict:
        try:
            self._save()  # fail now, not after the user has approved
        except OSError as e:
            raise ToolError(f"Cannot write to {self.path.parent} (MCP_DATA_DIR): {e}") from e
        r = await self._plex_tv("POST", PINS_URL, data={"strong": "true"})
        if r.status_code >= 400:
            raise ToolError(f"plex.tv refused to start the sign-in: HTTP {r.status_code}")
        self._pin = r.json()
        return self._pending()

    def _pending(self) -> dict:
        query = urlencode({"clientID": self.client_id, "code": self._pin["code"],
                           "context[device][product]": PRODUCT})
        return {"status": "pending", "url": f"https://app.plex.tv/auth#?{query}",
                "message": "Ask the user to open this URL and sign in with the account that owns the "
                           "Plex server, then call plex_login again."}

    async def login(self, client: ServiceClient) -> dict:
        """First call: returns the URL to open. Next call: collects and stores the token."""
        if self._pin is None:
            return await self._start()
        r = await self._plex_tv("GET", f"{PINS_URL}/{self._pin['id']}")
        if r.status_code == 404:  # expired
            return await self._start()
        if r.status_code >= 400:
            raise ToolError(f"plex.tv: HTTP {r.status_code} while checking the sign-in")
        token = r.json().get("authToken")
        if not token:
            return self._pending()
        self._pin = None
        # server preferences are only readable by the server's owner
        await client.request("GET", "/:/prefs", headers={"X-Plex-Token": token})
        self.token = token
        self._save()
        return {"status": "linked", "message": "Plex is linked. The token is stored on the server."}
