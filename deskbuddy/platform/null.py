"""Do-nothing platform services: what Windows v1 ships for the parts that are out of scope."""
from __future__ import annotations

from typing import Optional

from deskbuddy.contracts import WindowSnapshot

__all__ = ["NullWatcher", "NullFocus"]


class NullWatcher:
    """WindowWatcher that sees nothing. Chat and Cowork state is out of scope for v1.

    To add a real one: implement contracts.WindowWatcher (UI Automation over the Claude
    window), return the /app payload from docs/PROTOCOL.md, and pass it to the launcher in
    place of this class. Nothing else changes.
    """

    @property
    def available(self) -> bool:
        return False

    @property
    def poll_seconds(self) -> float:
        return 60.0

    def snapshot(self) -> Optional[WindowSnapshot]:
        return None


class NullFocus:
    """FocusProvider that never claims the person is looking at Claude."""

    @property
    def front(self) -> bool:
        return False

    @property
    def account(self) -> Optional[str]:
        return None

    @property
    def code_session(self) -> Optional[str]:
        return None
