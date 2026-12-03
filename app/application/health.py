"""Framework-neutral application readiness use case."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal


@dataclass(frozen=True)
class HealthStatus:
    """Minimal liveness/readiness result for the foundation application."""

    status: Literal["ok", "error"]
    database: Literal["connected", "unavailable"]
    ready: bool


class CheckHealth:
    """Check application readiness through an injected infrastructure probe."""

    def __init__(self, database_probe: Callable[[], bool]) -> None:
        self._database_probe = database_probe

    def execute(self) -> HealthStatus:
        """Return a safe readiness result without exposing connection details."""
        try:
            database_ready = self._database_probe()
        except Exception:
            database_ready = False

        if database_ready:
            return HealthStatus(status="ok", database="connected", ready=True)
        return HealthStatus(status="error", database="unavailable", ready=False)
