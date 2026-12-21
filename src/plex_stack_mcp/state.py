"""État global : la Stack est créée au démarrage du serveur (ou injectée par les tests)."""

from __future__ import annotations

from .client import Stack


class _State:
    stack: Stack | None = None

    def s(self) -> Stack:
        if self.stack is None:
            raise RuntimeError("Stack non initialisée")
        return self.stack


state = _State()
