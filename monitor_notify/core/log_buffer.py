"""In-process ring buffer of formatted log records.

Installed by ``logging_config._configure`` on the root logger. Kept
bounded so process memory does not grow with uptime. Used by the
``/report`` Discord command to build a log summary without needing to
read a file, which matters in containerised deployments where stdout is
the log sink.
"""
from __future__ import annotations

import collections
import logging
import threading
from typing import List, Optional

DEFAULT_CAPACITY = 20000

_lock = threading.Lock()
_buffer: Optional["LogRingBuffer"] = None


class LogRingBuffer(logging.Handler):
    """Stores the last N formatted log records in a bounded deque."""

    def __init__(self, capacity: int = DEFAULT_CAPACITY) -> None:
        super().__init__()
        self._capacity = capacity
        self._records: "collections.deque[str]" = collections.deque(maxlen=capacity)
        self._records_lock = threading.Lock()

    @property
    def capacity(self) -> int:
        return self._capacity

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:
            # A misbehaving formatter must never take the logging system
            # down with it.
            return
        with self._records_lock:
            self._records.append(line)

    def lines(self) -> List[str]:
        with self._records_lock:
            return list(self._records)

    def __len__(self) -> int:
        with self._records_lock:
            return len(self._records)


def install(
    capacity: int = DEFAULT_CAPACITY,
    level: int = logging.INFO,
) -> LogRingBuffer:
    """Install the ring buffer on the root logger. Idempotent.

    On first call the buffer is created and attached. On later calls
    the same instance is returned; if it has been detached (a
    reconfiguration stripped root handlers) it is re-attached. The
    accumulated history survives either way.
    """
    global _buffer
    with _lock:
        root = logging.getLogger()

        if _buffer is not None:
            if _buffer not in root.handlers:
                root.addHandler(_buffer)
            return _buffer

        buffer = LogRingBuffer(capacity=capacity)
        buffer.setLevel(level)
        buffer.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        root.addHandler(buffer)
        _buffer = buffer
        return buffer


def get_buffer() -> Optional[LogRingBuffer]:
    """Return the installed ring buffer, or None if install() has not run."""
    with _lock:
        return _buffer