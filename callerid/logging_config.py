"""Logging setup.

Called at import time by the composition root (``callerid/app.py``) so that logs appear whether
the process is started with ``python -m callerid.app`` or with an ASGI server pointed at
``callerid.app:app``.
"""

from __future__ import annotations

import logging

_LOG_FORMAT = "%(asctime)s  %(levelname)-8s  %(name)s  %(message)s"


def configure_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(level=level, format=_LOG_FORMAT)
