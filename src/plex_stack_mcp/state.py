"""Global state: the Stack is created at server startup (or injected by tests)."""

from __future__ import annotations

from .client import Stack


class _State:
    stack: Stack | None = None

    def s(self) -> Stack:
        if self.stack is None:
            raise RuntimeError("Stack not initialized")
        return self.stack


state = _State()
