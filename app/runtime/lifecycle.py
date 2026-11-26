"""Service lifecycle helpers."""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def shutdown_all_services() -> None:
    try:
        from app.space.api import shutdown_space_service
        shutdown_space_service()
    except Exception as exc:
        logger.warning("Error shutting down space service: %s", exc)

    try:
        from app.workspace.api import shutdown_service
        shutdown_service()
    except Exception as exc:
        logger.warning("Error shutting down workspace service: %s", exc)
