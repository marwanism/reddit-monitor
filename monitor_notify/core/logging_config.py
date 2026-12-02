"""Application logging configuration.

Configures the root logger for stdout/stderr separation and installs
the in-process log ring buffer used by the /report command. This module
is the single source of truth for root logger handlers; other modules
should not add handlers directly.

The ring buffer is preserved across reconfigurations so a test harness
that imports this module more than once does not silently lose the
accumulated history.
"""
from __future__ import annotations

import logging
import os
import sys

from .log_buffer import install as install_log_buffer


def _level_from_env() -> int:
    raw = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    return getattr(logging, raw, logging.INFO)


class _BelowLevel(logging.Filter):
    def __init__(self, max_level: int) -> None:
        super().__init__()
        self.max_level = max_level

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < self.max_level


def _configure() -> logging.Logger:
    root = logging.getLogger()
    level = _level_from_env()
    root.setLevel(level)

    # Avoid duplicate handlers when this module is imported by several
    # modules. The ring buffer is preserved by log_buffer.install() below.
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(level)
    stdout_handler.addFilter(_BelowLevel(logging.WARNING))
    stdout_handler.setFormatter(formatter)

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    stderr_handler.setFormatter(formatter)

    root.addHandler(stdout_handler)
    root.addHandler(stderr_handler)

    buffer = install_log_buffer()
    buffer.setLevel(level)

    return logging.getLogger("monitor_notify")


logger = _configure()