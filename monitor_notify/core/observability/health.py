"""HTTP health endpoint.

Three routes on one port:

  GET /health, /healthz, /    current snapshot; 200 when fresh, 503
                              when the browser loop is stalled
  GET /report/health          the accumulated HealthSample list, the
                              service role, and the container id, as
                              JSON; consumed by the Discord container's
                              /report command over the private network

The endpoint is deliberately stdlib-only. It runs on its own daemon
thread, returns immediately from start_health_server, and never blocks
on the browser loop: the snapshot it reads is in-memory state.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple

from ..browser.session_manager import (
    BrowserSessionManager,
    RECOVERY_WATCHDOG_TIMEOUT_SECONDS,
)
from ..config import CONTAINER_ID, SERVICE_ROLE
from .health_sampler import get_sampler

logger = logging.getLogger(__name__)


DEFAULT_HEALTH_PORT = int(os.getenv("HEALTH_PORT", "8081"))
DEFAULT_HEALTH_HOST = os.getenv("HEALTH_HOST", "0.0.0.0")


def build_health_snapshot(
    session_manager: Optional[BrowserSessionManager],
) -> Tuple[Dict[str, Any], int]:
    """Return ``(payload, http_status)`` for the /health routes.

    200 when the browser loop heartbeat is fresh, 503 when it is stale
    or when no session manager is published. All reads are in-memory;
    a stalled loop does not block the response.
    """
    if session_manager is None:
        return {"status": "no_manager"}, 503

    try:
        health = session_manager.browser_health_snapshot()
    except Exception as exc:
        return {"status": "error", "error": str(exc)}, 503

    heartbeat_age = health.get("refresh_loop_seconds_since_heartbeat")
    stalled = (
        heartbeat_age is not None
        and heartbeat_age > RECOVERY_WATCHDOG_TIMEOUT_SECONDS
    )
    payload: Dict[str, Any] = {
        "status": "stalled" if stalled else "ok",
        "heartbeat_timeout_seconds": RECOVERY_WATCHDOG_TIMEOUT_SECONDS,
        "browser": health,
    }
    return payload, (503 if stalled else 200)


def _build_report_health_payload() -> Dict[str, Any]:
    """Return the payload for GET /report/health.

    Includes `service_role` so the aggregator can exclude non-polling
    containers from the fleet coverage metric. Without it, a Discord
    container (which is always healthy by construction, since it never
    talks to a source) would trivially satisfy "at least one healthy"
    in every bucket.
    """
    sampler = get_sampler()
    if sampler is None:
        return {
            "container_id": CONTAINER_ID,
            "service_role": SERVICE_ROLE,
            "interval_seconds": 0.0,
            "samples": [],
            "error": "sampler is not running",
        }
    samples = [json.loads(s.to_json_line()) for s in sampler.samples()]
    return {
        "container_id": CONTAINER_ID,
        "service_role": SERVICE_ROLE,
        "interval_seconds": sampler.interval_seconds,
        "samples": samples,
    }


class _HealthHandler(BaseHTTPRequestHandler):
    session_manager: Optional[BrowserSessionManager] = None

    def do_GET(self) -> None:  # noqa: N802
        route = self.path.split("?", 1)[0]

        if route in {"/health", "/healthz", "/"}:
            payload, status = build_health_snapshot(self.session_manager)
            self._send_json(payload, status)
            return

        if route == "/report/health":
            self._send_json(_build_report_health_payload(), 200)
            return

        self.send_response(404)
        self.end_headers()

    def _send_json(self, payload: Dict[str, Any], status: int) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("health-server: " + fmt, *args)


def start_health_server(
    session_manager: BrowserSessionManager,
    *,
    port: Optional[int] = None,
    host: Optional[str] = None,
) -> ThreadingHTTPServer:
    """Start a background HTTP server and return it. Idempotent per
    process: callers should hold a reference for the process lifetime.
    """
    bound_port = port if port is not None else DEFAULT_HEALTH_PORT
    bound_host = host if host is not None else DEFAULT_HEALTH_HOST

    class _BoundHealthHandler(_HealthHandler):
        pass

    _BoundHealthHandler.session_manager = session_manager

    server = ThreadingHTTPServer((bound_host, bound_port), _BoundHealthHandler)
    thread = threading.Thread(
        target=server.serve_forever,
        name="health-server",
        daemon=True,
    )
    thread.start()
    logger.info(
        "Health server listening on http://%s:%d (routes: /health, /report/health)",
        bound_host, bound_port,
    )
    return server