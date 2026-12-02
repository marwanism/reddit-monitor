"""Process-wide singletons.

Set by main.py at startup and consumed by the polling engine,
notification consumer, and Discord commands. Thread-safe.

The session manager and health server types are typed as Any for now
because their concrete implementations arrive in commit 2. Once they
land, replace Any with the real types and add import-time checks.
"""
from __future__ import annotations

import contextlib
import threading
from http.server import ThreadingHTTPServer
from typing import Any, Optional

_LOCK = threading.RLock()

_session_manager: Optional[Any] = None
_health_server: Optional[ThreadingHTTPServer] = None
_local_poller_active = False


# ---------------------------------------------------------------------------
# Session manager
# ---------------------------------------------------------------------------

def set_session_manager(manager: Optional[Any]) -> None:
    global _session_manager
    with _LOCK:
        _session_manager = manager


def get_session_manager() -> Any:
    with _LOCK:
        manager = _session_manager
    if manager is None:
        raise RuntimeError(
            "The shared session manager has not been initialized."
        )
    return manager


# ---------------------------------------------------------------------------
# Local poller flag
# ---------------------------------------------------------------------------

def set_local_poller_active(active: bool) -> None:
    """Record whether a poller runs in this process.

    Set by main.py. Used by discovery modules to decide whether
    /watch can hand a fetch off to the local poller (combined mode) or
    must fetch directly through the shared browser (discord-only mode).
    """
    global _local_poller_active
    with _LOCK:
        _local_poller_active = bool(active)


def has_local_poller() -> bool:
    with _LOCK:
        return _local_poller_active


# ---------------------------------------------------------------------------
# Health server
# ---------------------------------------------------------------------------

def set_health_server(server: ThreadingHTTPServer) -> None:
    global _health_server
    with _LOCK:
        _health_server = server


def stop_health_server() -> None:
    global _health_server
    with _LOCK:
        server = _health_server
        _health_server = None
    if server is None:
        return
    with contextlib.suppress(Exception):
        server.shutdown()
    with contextlib.suppress(Exception):
        server.server_close()


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

_database: Optional[Any] = None


def set_database(db: Optional[Any]) -> None:
    """Publish the process-wide Database instance."""
    global _database
    with _LOCK:
        _database = db


def get_database() -> Any:
    """Return the published Database instance or raise."""
    with _LOCK:
        db = _database
    if db is None:
        raise RuntimeError(
            "The Database has not been initialized. "
            "Call runtime.set_database() at startup."
        )
    return db


# ---------------------------------------------------------------------------
# Health server
# ---------------------------------------------------------------------------

def start_health_server(
    *,
    port: Optional[int] = None,
    host: Optional[str] = None,
) -> Optional[ThreadingHTTPServer]:
    """Start the process-wide health server if not already running.

    Idempotent: returns the existing server on repeated calls. Returns
    None if the session manager has not been published; the caller
    should call this after set_session_manager().
    """
    global _health_server
    with _LOCK:
        if _health_server is not None:
            return _health_server
        manager = _session_manager

    if manager is None:
        return None

    from .observability.health import start_health_server as _start

    server = _start(manager, port=port, host=host)
    with _LOCK:
        _health_server = server
    return server