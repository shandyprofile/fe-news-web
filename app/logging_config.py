"""Standard-library logging setup for the application."""

from __future__ import annotations

import logging


def configure_logging(level: str) -> None:
    """Configure predictable logs without including secrets or request bodies."""
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
