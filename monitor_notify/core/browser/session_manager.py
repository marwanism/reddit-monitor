"""Shared browser identity with a persistent lightweight keeper page.

One browser context per container, shared by every source the
container talks to. Source-specific behaviour — which statuses mean
"blocked", which URLs count as a WAF probe, which cookies a session
must carry, how aggressive the recovery should be — is declared in a
`SourceProfile` and passed to the manager at construction. The manager
itself has no knowledge of any particular source.

Design notes:

- The browser runs on its own thread with its own asyncio loop.
  Public methods bridge to it via `asyncio.run_coroutine_threadsafe`.
- Every Playwright await in the renderer path is bounded. A crashed
  renderer cannot stall the loop indefinitely.
- `_run_coro` bounds `future.result()` so a wedged loop surfaces as a
  `TimeoutError` on the caller's thread.
- A dedicated thread-based watchdog monitors the refresh loop's
  heartbeat independently of the asyncio loop and kills the process
  after two consecutive stall episodes (container manager restarts).
- WAF recovery is a staged pipeline: cooldown, probes, soft recovery,
  profile reset. The pipeline only runs for sources whose profile
  declares hard block statuses.
- The fresh-identity probe (a one-off test of whether a peer browser
  on the same egress IP is trusted during a block) is opt-in per
  profile; the target URL and params come from the profile.

Ported from pokemon_bot/retailers/session_manager.py with the
following changes:

  * `site` / `retailer` -> `source`
  * `SiteConfig` -> `SourceProfile` (now carries per-source tuning)
  * `_SiteState` -> `_SourceState`
  * `SENSOR_REFRESH_INTERVAL_SECONDS` -> `profile.sensor_refresh_interval_seconds`
  * `REQUIRED_SESSION_COOKIES` -> `profile.required_session_cookies`
  * `SERIALIZED_REQUEST_SITES` -> `profile.serialize_requests`
  * `WAF_BLOCK_STATUSES` / `HARD_BLOCK_STATUSES` -> `profile.waf_block_statuses` / `profile.hard_block_statuses`
  * All `WAF_PROBE_*`, `WAF_SOFT_*`, `WAF_PROFILE_*`, `TARGET_*` constants -> `profile.waf_*` fields
  * `_is_target_probe_url` -> `_is_probe_url(state, url)` reading `profile.probe_url_patterns`
  * `_probe_fresh_identity` now reads URL and params from the profile
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import os
import random
import re
import shutil
import signal as _signal
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import urlparse

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright

from ..observability.call_audit import SourceCallAudit
from .diagnostics import (
    RetailerDiagnostics,
    classify_reason,
    is_fatal_browser_reason,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Cross-source constants
# ---------------------------------------------------------------------------
#
# These do not vary by source. Per-source behaviour lives in
# SourceProfile below.

BROWSER_REQUEST_RETRIES = 2
BROWSER_TEMP_PAGE_CONCURRENCY = 1
BROWSER_REQUEST_CONCURRENCY = 6
LAZY_BOOTSTRAP_SETTLE_SECONDS = 0.35
BROWSER_RENDERER_PAGE_IDLE_SECONDS = 20.0

SITE_RETRY_BASE_SECONDS = 30.0
SITE_RETRY_MAX_SECONDS = 300.0

# Bounded timeouts for previously-unbounded awaits.
SITE_STATE_CLEAR_TIMEOUT_SECONDS = 20.0
CDP_OPERATION_TIMEOUT_SECONDS = 5.0
COOKIE_READ_TIMEOUT_SECONDS = 5.0
PLAYWRIGHT_CALL_TIMEOUT_SECONDS = 15.0
PROBE_RACE_DEFER_SECONDS = 2.0
PROBE_IN_FLIGHT_MAX_SECONDS = 60.0
SAFE_CLOSE_TIMEOUT_SECONDS = 5.0
FAILED_RESPONSE_PREVIEW_CHARS = 1024

# Watchdog.
RECOVERY_WATCHDOG_INTERVAL_SECONDS = 30.0
RECOVERY_WATCHDOG_TIMEOUT_SECONDS = 90.0
WATCHDOG_EXIT_ON_STALL = True
WATCHDOG_STALL_EPISODES_BEFORE_EXIT = 2

# Hard ceiling on a single _run_coro call.
BROWSER_FUTURE_TIMEOUT_SECONDS = 120.0

# Fresh-identity probe.
FRESH_IDENTITY_PROBE_TIMEOUT_SECONDS = 90.0

# Block diagnostics.
BLOCK_DIAGNOSTIC_MIN_INTERVAL_SECONDS = 30.0
BLOCK_HEADER_PREFIXES = (
    "x-px", "x-akamai", "akamai-", "x-reference", "x-request-id", "server",
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class StaleBrowserGeneration(RuntimeError):
    """Raised when a Playwright operation outlives the browser generation it used."""


class WafCooldownActive(RuntimeError):
    """Raised when a source is in an intentional WAF probe cooldown window."""

    def __init__(self, source_key: str, retry_after: float):
        self.source_key = source_key
        self.retry_after = max(0.0, float(retry_after))
        super().__init__(
            f"{source_key} WAF cooldown active; next probe in {self.retry_after:.1f}s"
        )


# ---------------------------------------------------------------------------
# SourceProfile
# ---------------------------------------------------------------------------

@dataclass
class SourceProfile:
    """Declares one source's identity and per-source tuning.

    A container constructs one profile per source it talks to and hands
    the list to `BrowserSessionManager`. The manager reads everything
    from the profile: navigation timeouts, WAF block statuses, cookie
    requirements, sensor refresh interval, WAF probe/cooldown tuning,
    serialization, and (optionally) the fresh-identity probe payload.

    Defaults are tuned for a plain source with no WAF:

      * No hard block statuses -> no recovery pipeline, no probes.
      * No session cookies required -> lazy API bootstrap only.
      * No sensor refresh -> trust does not decay, no real-page visits.
      * No request serialization -> concurrent raw calls allowed.

    A WAF-protected source sets `waf_block_statuses`,
    `hard_block_statuses`, `probe_url_patterns`, and typically
    `sensor_refresh_interval_seconds` and `serialize_requests=True`.
    """

    #: The key used throughout the framework for this source.
    key: str
    #: A landing page the manager can navigate to for a real-page visit.
    start_url: str
    #: Human-readable name for logs.
    display_name: str = ""

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------
    navigation_timeout_seconds: float = 20.0
    retry_interval_seconds: float = SITE_RETRY_BASE_SECONDS
    max_retry_backoff_seconds: float = SITE_RETRY_MAX_SECONDS
    max_navigation_attempts: int = 2

    # ------------------------------------------------------------------
    # Session cookies
    # ------------------------------------------------------------------
    #: If any of these cookies is missing from the context, a renderer
    #: bootstrap is triggered on the next session establishment.
    required_session_cookies: tuple[str, ...] = ()

    # ------------------------------------------------------------------
    # Real-page (sensor) refresh
    # ------------------------------------------------------------------
    #: If set, the manager schedules periodic real-page visits so that
    #: sources whose trust decays under API-only traffic get renewed.
    #: None disables the sensor loop for this source.
    sensor_refresh_interval_seconds: Optional[float] = None

    # ------------------------------------------------------------------
    # WAF classification
    # ------------------------------------------------------------------
    #: Statuses that are treated as a WAF block but do not necessarily
    #: imply the session is unusable.
    waf_block_statuses: frozenset[int] = field(
        default_factory=lambda: frozenset({401, 403, 429})
    )
    #: Statuses that mark the site cold and enter the recovery pipeline.
    #: Empty means "no recovery pipeline for this source".
    hard_block_statuses: frozenset[int] = field(default_factory=frozenset)
    #: URL patterns that identify requests to the WAF-protected API
    #: (as opposed to the source's regular pages). Only consulted when
    #: the source is captcha_blocked, to decide whether a request is a
    #: probe.
    probe_url_patterns: tuple[re.Pattern[str], ...] = ()

    # ------------------------------------------------------------------
    # Request serialization
    # ------------------------------------------------------------------
    #: If True, raw requests to this source are serialized through a
    #: per-source lock, so a burst of command-time calls does not race
    #: the poller. Useful for sources whose WAF fingerprints request
    #: cadence.
    serialize_requests: bool = False

    # ------------------------------------------------------------------
    # WAF recovery tuning (only used when hard_block_statuses is set)
    # ------------------------------------------------------------------
    waf_probe_initial_seconds: float = 30.0
    waf_probe_max_seconds: float = 300.0
    waf_probe_backoff_multiplier: float = 2.0
    waf_soft_recovery_after_probes: int = 2
    waf_profile_reset_after_probes: int = 3
    profile_reset_cooldown_seconds: float = 600.0
    profile_post_reset_probe_seconds: float = 15.0
    soft_recovery_min_seconds: float = 90.0

    # ------------------------------------------------------------------
    # Fresh identity probe (opt-in, off by default)
    # ------------------------------------------------------------------
    #: If True, a one-off experiment runs at the start of every WAF
    #: episode: a fresh Chromium on the same container probes the
    #: source's API to test whether the block is per-browser or per-IP.
    fresh_identity_probe_enabled: bool = False
    fresh_identity_probe_url: Optional[str] = None
    fresh_identity_probe_params: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Per-source state
# ---------------------------------------------------------------------------

@dataclass
class _SourceState:
    config: SourceProfile
    page: Optional[Page] = None
    page_generation: int = 0
    last_refresh_monotonic: float = 0.0
    warm: bool = False
    consecutive_failures: int = 0
    next_retry_monotonic: float = 0.0
    captcha_blocked: bool = False
    page_last_used_monotonic: float = 0.0
    block_count: int = 0
    timeout_block_count: int = 0
    last_block_diag_monotonic: float = float("-inf")
    last_real_page_monotonic: float = 0.0
    next_sensor_refresh_monotonic: float = 0.0
    force_resync_requested: bool = False
    clear_state_requested: bool = False
    last_forced_resync_monotonic: float = float("-inf")
    request_state_lock: threading.Lock = field(default_factory=threading.Lock)
    resync_request_serial: int = 0
    pending_resync_serial: Optional[int] = None
    pending_resync_success_revision: Optional[int] = None
    successful_request_revision: int = 0
    last_successful_request_monotonic: float = 0.0
    last_successful_request_operation: Optional[str] = None
    successful_requests_since_sensor: int = 0
    sensor_attempt_count: int = 0
    sensor_success_count: int = 0
    sensor_failure_count: int = 0
    sensor_consecutive_failures: int = 0
    last_sensor_attempt_monotonic: float = 0.0
    last_sensor_success_monotonic: float = 0.0
    last_sensor_failure_monotonic: float = 0.0
    last_sensor_duration_ms: Optional[float] = None
    waf_recovery_failure_count: int = 0
    last_profile_reset_monotonic: float = float("-inf")
    profile_reset_count: int = 0
    next_recovery_monotonic: float = 0.0
    waf_episode_started_monotonic: float = 0.0
    waf_probe_count: int = 0
    waf_probe_failure_count: int = 0
    waf_probe_success_count: int = 0
    last_waf_probe_monotonic: float = 0.0
    last_waf_probe_status: Optional[int] = None
    next_waf_probe_monotonic: float = 0.0
    waf_probe_in_flight: bool = False
    waf_soft_recovery_attempted: bool = False
    waf_fresh_probe_attempted: bool = False
    resync_requested: threading.Event = field(default_factory=threading.Event)


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------

@dataclass
class RawHttpResult:
    status: int
    headers: Dict[str, str]
    body: bytes
    ok: bool
    url: str


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------

class BrowserSessionManager:
    """Own one persistent Chromium context and share it across all sources."""

    def __init__(
        self,
        sources: Sequence[SourceProfile],
        *,
        user_data_dir: str = "./.browser_profile",
        headless: bool = False,
        viewport: Optional[dict] = None,
        locale: str = "en-US",
        extra_launch_args: Optional[list[str]] = None,
    ):
        if not sources:
            raise ValueError("BrowserSessionManager needs at least one SourceProfile")

        self.sources: Dict[str, SourceProfile] = {s.key: s for s in sources}
        self.user_data_dir = user_data_dir
        self.headless = headless
        self.viewport = viewport or {"width": 1366, "height": 850}
        self.locale = locale
        self.extra_launch_args = list(extra_launch_args or [])
        self._diagnostics = RetailerDiagnostics()
        self._call_audit = SourceCallAudit()

        self._playwright: Optional[Playwright] = None
        self._context: Optional[BrowserContext] = None
        self._states: Dict[str, _SourceState] = {
            key: _SourceState(config=cfg) for key, cfg in self.sources.items()
        }
        self._source_locks: Dict[str, asyncio.Lock] = {}
        self._raw_request_locks: Dict[str, asyncio.Lock] = {}
        self._temp_page_semaphore: Optional[asyncio.Semaphore] = None
        self._request_semaphore: Optional[asyncio.Semaphore] = None

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._refresh_task: Optional[asyncio.Task] = None
        self._sensor_task: Optional[asyncio.Task] = None
        self._recovery_lock: Optional[asyncio.Lock] = None
        self._recovery_event: Optional[asyncio.Event] = None
        self._recovering = False
        self._browser_generation = 0
        self._browser_restart_count = 0
        self._keeper_page: Optional[Page] = None
        self._context_close_observed = False
        self._closing_browser = False
        self._recovery_exception: Optional[BaseException] = None
        self._startup_exception: Optional[BaseException] = None
        self._ready = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._refresh_loop_heartbeat = 0.0
        self._watchdog_thread: Optional[threading.Thread] = None
        self._stopping = threading.Event()

    # ------------------------------------------------------------------
    # Public thread-safe API
    # ------------------------------------------------------------------

    def start(self, ready_timeout: float = 180.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            if self.is_ready:
                return
            raise RuntimeError("BrowserSessionManager startup is already in progress.")

        self._ready.clear()
        self._startup_exception = None
        self._recovery_exception = None
        self._stopping.clear()
        self._thread = threading.Thread(
            target=self._thread_main,
            name="browser-session-manager",
            daemon=True,
        )
        self._thread.start()

        if not self._ready.wait(timeout=ready_timeout):
            raise TimeoutError(
                f"BrowserSessionManager did not become ready within {ready_timeout}s"
            )

        if self._startup_exception is not None:
            raise RuntimeError(
                "BrowserSessionManager failed during startup"
            ) from self._startup_exception

        if self._thread is not None and not self._thread.is_alive() and not self.is_ready:
            raise RuntimeError("BrowserSessionManager worker thread stopped during startup")

        self._watchdog_thread = threading.Thread(
            target=self._watchdog_thread_main,
            name="browser-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def stop(self) -> None:
        self._stopping.set()
        loop = self._loop
        thread = self._thread
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive():
            thread.join(timeout=30)
        self._ready.clear()

    def request_resync(
        self,
        source_key: str,
        *,
        force: bool = False,
        clear_state: bool = False,
    ) -> None:
        state = self._states.get(source_key)
        if state is None:
            return

        with state.request_state_lock:
            state.resync_request_serial += 1
            state.pending_resync_serial = state.resync_request_serial
            state.pending_resync_success_revision = state.successful_request_revision
            if force:
                state.force_resync_requested = True
            if clear_state:
                state.clear_state_requested = True

        state.resync_requested.set()

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set()

    def is_source_warm(self, source_key: str) -> bool:
        state = self._states.get(source_key)
        return bool(state and state.warm)

    def source_consecutive_failures(self, source_key: str) -> int:
        state = self._states.get(source_key)
        return state.consecutive_failures if state else 0

    @property
    def browser_restart_count(self) -> int:
        return self._browser_restart_count

    def browser_health_snapshot(self) -> Dict[str, Any]:
        sensor_sources = {
            key for key, cfg in self.sources.items()
            if cfg.sensor_refresh_interval_seconds is not None
        }
        return {
            "ready": self.is_ready,
            "recovering": self._recovering,
            "browser_generation": self._browser_generation,
            "browser_restart_count": self._browser_restart_count,
            "warm_sources": [k for k, s in self._states.items() if s.warm],
            "cold_sources": [k for k, s in self._states.items() if not s.warm],
            "captcha_blocked_sources": [
                k for k, s in self._states.items() if s.captcha_blocked
            ],
            "pages": self._browser_page_count(),
            "keeper_page_open": self._keeper_page_is_open(),
            "context_close_observed": self._context_close_observed,
            "locked_source_locks": [
                k for k, lock in self._source_locks.items() if lock.locked()
            ],
            "refresh_loop_seconds_since_heartbeat": round(
                max(0.0, time.monotonic() - self._refresh_loop_heartbeat), 1
            ) if self._refresh_loop_heartbeat else None,
            "timeout_blocks": {
                k: s.timeout_block_count
                for k, s in self._states.items()
                if s.timeout_block_count
            },
            "waf_recovery_failures": {
                k: s.waf_recovery_failure_count
                for k, s in self._states.items()
                if s.waf_recovery_failure_count
            },
            "profile_reset_counts": {
                k: s.profile_reset_count
                for k, s in self._states.items()
                if s.profile_reset_count
            },
            "waf_probe_state": {
                k: {
                    "probe_count": s.waf_probe_count,
                    "probe_failures": s.waf_probe_failure_count,
                    "probe_successes": s.waf_probe_success_count,
                    "probe_in_flight": s.waf_probe_in_flight,
                    "seconds_blocked": (
                        round(time.monotonic() - s.waf_episode_started_monotonic, 1)
                        if s.waf_episode_started_monotonic
                        else None
                    ),
                    "seconds_until_next_probe": round(
                        max(0.0, s.next_waf_probe_monotonic - time.monotonic()), 1
                    ) if s.next_waf_probe_monotonic else None,
                    "soft_recovery_attempted": s.waf_soft_recovery_attempted,
                    "fresh_probe_attempted": s.waf_fresh_probe_attempted,
                    "last_probe_status": s.last_waf_probe_status,
                }
                for k, s in self._states.items()
                if s.waf_episode_started_monotonic or s.waf_probe_count
            },
            "sensor_refreshes": {
                k: {
                    "attempts": s.sensor_attempt_count,
                    "successes": s.sensor_success_count,
                    "failures": s.sensor_failure_count,
                    "consecutive_failures": s.sensor_consecutive_failures,
                }
                for k, s in self._states.items()
                if k in sensor_sources
            },
        }

    # ------------------------------------------------------------------
    # Raw HTTP
    # ------------------------------------------------------------------

    def request_get(
        self,
        url: str,
        *,
        params: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout_ms: Optional[float] = None,
        max_redirects: Optional[int] = None,
    ) -> RawHttpResult:
        return self._run_coro(
            self._do_request(
                "GET", url,
                params=params, headers=headers, data=None,
                timeout_ms=timeout_ms, max_redirects=max_redirects,
            )
        )

    def request_post(
        self,
        url: str,
        *,
        params: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Any] = None,
        timeout_ms: Optional[float] = None,
    ) -> RawHttpResult:
        return self._run_coro(
            self._do_request(
                "POST", url,
                params=params, headers=headers, data=data,
                timeout_ms=timeout_ms, max_redirects=None,
            )
        )

    def get_cookie_value(self, domain_substring: str, name: str) -> Optional[str]:
        return self._run_coro(self._get_cookie_value(domain_substring, name))

    # ------------------------------------------------------------------
    # Fetch from page
    # ------------------------------------------------------------------

    def fetch_from_page(
        self,
        source_key: str,
        url: str,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        body: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Run `fetch()` in a real page context. Page is short-lived."""
        state = self._states.get(source_key)
        if state is None:
            self._diagnostics.record(
                source_key=source_key,
                event="fetch_unavailable",
                operation="fetch_from_page",
                url=url,
                message="Unknown source key.",
            )
            return None

        async def _do_fetch() -> Dict[str, Any]:
            await self._wait_for_recovery()
            generation = self._browser_generation
            self._assert_browser_generation(generation)
            lock = self._source_locks[state.config.key]

            async with lock:
                generation = self._browser_generation
                self._assert_browser_generation(generation)
                page = await self._ensure_renderer_page(state)

                effective_headers = dict(headers or {})
                effective_headers.setdefault("sec-fetch-mode", "cors")
                effective_headers.setdefault("sec-fetch-site", "same-origin")
                effective_headers.setdefault("sec-fetch-dest", "empty")

                started = time.monotonic()
                try:
                    async with self._request_semaphore:  # type: ignore[arg-type]
                        result = await page.evaluate(
                            """
                            async ({ url, method, headers, body }) => {
                                const options = { method, headers };
                                if (body !== null && body !== undefined) {
                                    options.body = body;
                                }
                                const response = await fetch(url, options);
                                const text = await response.text();
                                return {
                                    status: response.status,
                                    ok: response.ok,
                                    text,
                                    url: response.url,
                                };
                            }
                            """,
                            {
                                "url": url,
                                "method": method.upper(),
                                "headers": effective_headers,
                                "body": body,
                            },
                        )

                    result_status = result.get("status")
                    result_ok = bool(result.get("ok"))
                    result_text = str(result.get("text") or "")
                    result_url = str(result.get("url") or url)
                    self._assert_browser_generation(generation)
                    state.page_last_used_monotonic = time.monotonic()

                    preview = None
                    if isinstance(result_status, int) and not result_ok:
                        preview = result_text[:FAILED_RESPONSE_PREVIEW_CHARS]

                    self._call_audit.record(
                        source_key=source_key,
                        operation="fetch_from_page",
                        method=method,
                        url=url,
                        started_monotonic=started,
                        status=(int(result_status) if isinstance(result_status, int) else None),
                        ok=result_ok,
                        response_url=result_url,
                        request_headers=effective_headers,
                        request_body=body,
                        response_bytes=len(result_text.encode("utf-8", "replace")),
                        response_preview=preview,
                        browser_generation=generation,
                        attempt=1,
                    )

                    if isinstance(result_status, int) and result_status in state.config.waf_block_statuses:
                        self._handle_waf_block(
                            state,
                            status=result_status,
                            body_text=result_text,
                            url=url,
                            operation="fetch_from_page",
                        )
                    elif isinstance(result_status, int) and 200 <= result_status < 400:
                        state.warm = True
                        state.captcha_blocked = False
                        state.waf_recovery_failure_count = 0
                        with state.request_state_lock:
                            state.successful_request_revision += 1
                            state.last_successful_request_monotonic = time.monotonic()
                            state.last_successful_request_operation = "fetch_from_page"
                            state.successful_requests_since_sensor += 1

                    return {
                        "status": result_status,
                        "ok": result_ok,
                        "text": result_text,
                        "url": result_url,
                    }
                except Exception as exc:
                    self._call_audit.record(
                        source_key=source_key,
                        operation="fetch_from_page",
                        method=method,
                        url=url,
                        started_monotonic=started,
                        status=None,
                        ok=False,
                        response_url=None,
                        request_headers=effective_headers,
                        request_body=body,
                        browser_generation=generation,
                        attempt=1,
                        error=exc,
                    )
                    raise

        for attempt in range(2):
            restart_count_before = self._browser_restart_count
            try:
                return self._run_coro(_do_fetch())
            except StaleBrowserGeneration:
                if attempt == 0:
                    continue
                return None
            except Exception as exc:
                fatal = self._is_fatal_exception(exc)
                self._diagnostics.record(
                    source_key=source_key,
                    event="page_fetch_exception",
                    operation="fetch_from_page",
                    url=url,
                    message=str(exc),
                    fatal_browser=fatal,
                    include_memory=fatal,
                )
                if fatal and attempt == 0 and self._browser_restart_count == restart_count_before:
                    self._run_coro(
                        self._recover_browser(
                            trigger="fetch_from_page",
                            source_key=source_key,
                            exception=exc,
                            url=url,
                        )
                    )
                    continue
                if attempt == 0 and fatal:
                    continue
                return None

        return None

    # ------------------------------------------------------------------
    # Bounded page close / await helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _safe_close_page(page: Optional[Page], *, label: str = "page") -> None:
        if page is None:
            return
        try:
            await asyncio.wait_for(page.close(), timeout=SAFE_CLOSE_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning(
                "Bounded %s.close() timed out after %.1fs; dropping page",
                label,
                SAFE_CLOSE_TIMEOUT_SECONDS,
            )
        except Exception:
            pass

    async def _bounded(
        self,
        coro,
        *,
        timeout: float,
        label: str,
        source_key: Optional[str] = None,
    ):
        try:
            return await asyncio.wait_for(coro, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "Playwright call %s exceeded %.1fs; abandoning call",
                label, timeout,
            )
            self._diagnostics.record(
                source_key=source_key or "unknown",
                event="playwright_call_timeout",
                operation=label,
                url=None,
                message=f"Playwright call {label} exceeded {timeout:.1f}s",
                extra={
                    "browser_generation": self._browser_generation,
                    "timeout_seconds": timeout,
                },
            )
            raise

    # ------------------------------------------------------------------
    # Renderer page lifecycle
    # ------------------------------------------------------------------

    async def _ensure_renderer_page(self, state: _SourceState) -> Page:
        generation = self._browser_generation
        self._assert_browser_generation(generation)
        assert self._context is not None

        page = state.page
        if (
            page is not None
            and state.page_generation == generation
            and not page.is_closed()
        ):
            state.page_last_used_monotonic = time.monotonic()
            return page

        if self._temp_page_semaphore is None:
            raise RuntimeError("Browser temporary-page semaphore is unavailable")

        async with self._temp_page_semaphore:
            generation = self._browser_generation
            self._assert_browser_generation(generation)
            page = state.page
            if (
                page is not None
                and state.page_generation == generation
                and not page.is_closed()
            ):
                state.page_last_used_monotonic = time.monotonic()
                return page

            if page is not None:
                await self._safe_close_page(page, label=state.config.key)
                state.page = None
                state.page_generation = 0

            page = await self._bounded(
                self._context.new_page(),
                timeout=PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
                label="new_page",
                source_key=state.config.key,
            )
            state.page = page
            state.page_generation = generation
            state.page_last_used_monotonic = time.monotonic()
            page.on(
                "crash",
                lambda p, st=state, g=generation: self._on_page_crash(st, p, g),
            )

            navigation_started = time.monotonic()
            navigation_response = None
            try:
                navigation_response = await page.goto(
                    state.config.start_url,
                    wait_until="commit",
                    timeout=int(state.config.navigation_timeout_seconds * 1000),
                )
                self._call_audit.record(
                    source_key=state.config.key,
                    operation="renderer_navigation",
                    method="GET",
                    url=state.config.start_url,
                    started_monotonic=navigation_started,
                    status=(navigation_response.status if navigation_response is not None else None),
                    ok=True,
                    response_url=page.url,
                    browser_generation=generation,
                    attempt=1,
                )
                self._assert_browser_generation(generation)
                await page.wait_for_timeout(int(LAZY_BOOTSTRAP_SETTLE_SECONDS * 1000))
                self._assert_browser_generation(generation)

                snapshot = await self._page_snapshot(page)
                if self._contains_challenge(snapshot, page.url):
                    self._mark_challenge(state)
                    raise RuntimeError(f"Challenge detected for {state.config.key}")

                state.captcha_blocked = False
                state.warm = True
                state.consecutive_failures = 0
                state.last_refresh_monotonic = time.monotonic()
                state.next_retry_monotonic = 0.0
                state.page_last_used_monotonic = state.last_refresh_monotonic
                return page
            except Exception as exc:
                self._call_audit.record(
                    source_key=state.config.key,
                    operation="renderer_navigation",
                    method="GET",
                    url=state.config.start_url,
                    started_monotonic=navigation_started,
                    status=(navigation_response.status if navigation_response is not None else None),
                    ok=False,
                    response_url=(page.url if page is not None else None),
                    browser_generation=generation,
                    attempt=1,
                    error=exc,
                )
                state.page = None
                state.page_generation = 0
                state.page_last_used_monotonic = 0.0
                await self._safe_close_page(page, label=state.config.key)
                raise

    # ------------------------------------------------------------------
    # Browser thread
    # ------------------------------------------------------------------

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._recovery_lock = asyncio.Lock()
        self._recovery_event = asyncio.Event()
        self._recovery_event.set()
        self._source_locks = {key: asyncio.Lock() for key in self._states}
        self._raw_request_locks = {key: asyncio.Lock() for key in self._states}
        self._temp_page_semaphore = asyncio.Semaphore(BROWSER_TEMP_PAGE_CONCURRENCY)
        self._request_semaphore = asyncio.Semaphore(BROWSER_REQUEST_CONCURRENCY)

        started = False
        try:
            loop.run_until_complete(self._async_startup())
            started = True
            self._refresh_task = loop.create_task(
                self._refresh_loop(), name="browser-resync-loop",
            )
            self._sensor_task = loop.create_task(
                self._sensor_refresh_loop(), name="browser-sensor-refresh-loop",
            )
            loop.run_forever()
        except Exception as exc:
            logger.exception("Fatal error in browser session manager worker")
            self._startup_exception = exc
            self._ready.set()
        finally:
            if started or self._context is not None or self._playwright is not None:
                with contextlib.suppress(Exception):
                    loop.run_until_complete(self._async_shutdown())
            with contextlib.suppress(Exception):
                loop.close()
            self._loop = None

    async def _async_startup(self) -> None:
        await self._launch_browser()

        # Defer the first sensor visit by a short window so the initial
        # polls have a chance to establish a normal session before
        # heavy real-page work begins.
        sensor_start_delay = 20.0
        sensor_now = time.monotonic() + sensor_start_delay
        for key, cfg in self.sources.items():
            if cfg.sensor_refresh_interval_seconds is None:
                continue
            state = self._states.get(key)
            if state is not None:
                state.next_sensor_refresh_monotonic = sensor_now

        self._refresh_loop_heartbeat = time.monotonic()
        self._ready.set()
        logger.info(
            "BrowserSessionManager ready. Sources: %s. "
            "One lightweight keeper page is retained; source pages "
            "are temporary. Generation=%s",
            ", ".join(self.sources.keys()),
            self._browser_generation,
        )

    async def _async_shutdown(self) -> None:
        for task_attr in ("_refresh_task", "_sensor_task"):
            task = getattr(self, task_attr)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                setattr(self, task_attr, None)
        await self._close_browser()

    async def _launch_browser(self, *, generation: Optional[int] = None) -> None:
        if generation is None:
            self._browser_generation += 1
            generation = self._browser_generation
        else:
            self._browser_generation = generation
        self._context_close_observed = False
        self._closing_browser = False
        self._keeper_page = None
        self._playwright = await async_playwright().start()
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-ipv6",
            "--disable-gpu",
            "--disable-dev-shm-usage",
        ]
        launch_args.extend(self.extra_launch_args)
        self._context = await self._playwright.chromium.launch_persistent_context(
            self.user_data_dir,
            headless=self.headless,
            viewport=self.viewport,
            locale=self.locale,
            args=launch_args,
            handle_sighup=False,
            handle_sigint=False,
            handle_sigterm=False,
        )

        self._context.on("close", self._on_context_close)

        restored_pages = list(self._context.pages)
        if restored_pages:
            keeper = restored_pages[0]
            with contextlib.suppress(Exception):
                await keeper.goto("about:blank", wait_until="commit", timeout=10000)
        else:
            keeper = await self._bounded(
                self._context.new_page(),
                timeout=PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
                label="new_keeper_page",
            )

        self._keeper_page = keeper
        keeper.on(
            "crash",
            lambda page, g=generation: self._on_keeper_page_crash(page, g),
        )
        keeper.on(
            "close",
            lambda page, g=generation: self._on_keeper_page_close(page, g),
        )

        for page in restored_pages[1:]:
            await self._safe_close_page(page, label="restored-page")

        logger.info(
            "Persistent browser launched: generation=%s pages=%s keeper_page_open=%s",
            generation,
            self._browser_page_count(),
            self._keeper_page_is_open(),
        )

    async def _close_browser(self) -> None:
        context = self._context
        playwright = self._playwright
        self._closing_browser = True
        self._keeper_page = None
        self._context = None
        self._playwright = None

        for state in self._states.values():
            state.page = None
            state.page_generation = 0
            state.page_last_used_monotonic = 0.0
            state.warm = False
            state.next_sensor_refresh_monotonic = 0.0

        if context is not None:
            with contextlib.suppress(Exception):
                await context.close()
        if playwright is not None:
            with contextlib.suppress(Exception):
                await playwright.stop()

        self._context_close_observed = False
        self._closing_browser = False

    def _browser_page_count(self) -> int:
        context = self._context
        if context is None or self._context_close_observed:
            return 0
        try:
            return len(context.pages)
        except Exception:
            return 0

    def _keeper_page_is_open(self) -> bool:
        page = self._keeper_page
        if page is None:
            return False
        try:
            return not page.is_closed()
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def _on_context_close(self, _context: BrowserContext) -> None:
        if self._closing_browser:
            logger.debug("Shared browser context closed during intentional shutdown.")
            return

        page_count = self._browser_page_count()
        self._context_close_observed = True
        self._keeper_page = None
        logger.error(
            "SHARED BROWSER CONTEXT CLOSED unexpectedly "
            "(generation=%s recovering=%s pages=%s)",
            self._browser_generation, self._recovering, page_count,
        )
        self._diagnostics.record(
            source_key="unknown",
            event="browser_context_closed",
            operation="context_close_event",
            url=None,
            message="Persistent browser context emitted its close event unexpectedly.",
            fatal_browser=True,
            include_memory=False,
            extra={
                "browser_generation": self._browser_generation,
                "browser_restart_count": self._browser_restart_count,
            },
        )

    def _on_keeper_page_crash(self, page: Page, generation: int) -> None:
        if self._closing_browser or generation != self._browser_generation:
            return
        logger.error(
            "Persistent browser keeper page crashed (generation=%s).", generation,
        )
        self._diagnostics.record(
            source_key="unknown",
            event="keeper_page_crash",
            operation="keeper_page",
            url="about:blank",
            message="The persistent browser keeper page renderer crashed.",
            fatal_browser=True,
            include_memory=False,
            extra={"browser_generation": generation},
        )
        self._keeper_page = None
        if self._loop is not None and not self._loop.is_closed():
            self._loop.create_task(
                self._recreate_keeper_page(generation),
                name="recreate-browser-keeper-page",
            )

    def _on_keeper_page_close(self, page: Page, generation: int) -> None:
        if self._closing_browser or generation != self._browser_generation:
            return
        logger.error(
            "Persistent browser keeper page closed unexpectedly "
            "(generation=%s context_close_observed=%s)",
            generation, self._context_close_observed,
        )
        self._keeper_page = None
        self._diagnostics.record(
            source_key="unknown",
            event="keeper_page_closed",
            operation="keeper_page",
            url="about:blank",
            message="The persistent browser keeper page closed unexpectedly.",
            fatal_browser=self._context_close_observed,
            include_memory=False,
            extra={"browser_generation": generation},
        )
        if self._loop is not None and not self._loop.is_closed():
            self._loop.create_task(
                self._recreate_keeper_page(generation),
                name="recreate-browser-keeper-page",
            )

    async def _recreate_keeper_page(self, generation: int) -> None:
        await asyncio.sleep(0)
        if (
            self._closing_browser
            or self._recovering
            or generation != self._browser_generation
            or self._context is None
            or self._context_close_observed
            or self._keeper_page_is_open()
        ):
            return

        try:
            page = await self._bounded(
                self._context.new_page(),
                timeout=PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
                label="new_keeper_page",
            )
            self._keeper_page = page
            page.on(
                "crash",
                lambda p, g=generation: self._on_keeper_page_crash(p, g),
            )
            page.on(
                "close",
                lambda p, g=generation: self._on_keeper_page_close(p, g),
            )
            logger.info(
                "Persistent browser keeper page recreated: generation=%s pages=%s",
                generation, self._browser_page_count(),
            )
        except Exception as exc:
            logger.error(
                "Failed to recreate persistent browser keeper page "
                "(generation=%s): %s", generation, exc,
            )
            self._diagnostics.record(
                source_key="unknown",
                event="keeper_page_recreate_failure",
                operation="keeper_page",
                url="about:blank",
                message=str(exc),
                fatal_browser=self._is_fatal_exception(exc),
                include_memory=False,
                extra={"browser_generation": generation},
            )

    # ------------------------------------------------------------------
    # Browser recovery
    # ------------------------------------------------------------------

    async def _recover_browser(
        self,
        *,
        trigger: str,
        source_key: Optional[str],
        exception: BaseException,
        url: Optional[str],
        reset_profile: bool = False,
    ) -> None:
        if self._recovery_lock is None or self._recovery_event is None:
            raise RuntimeError("Browser recovery primitives are not initialized")

        if self._recovering:
            await self._wait_for_recovery()
            if self._recovery_exception is not None:
                raise RuntimeError("Browser recovery failed") from self._recovery_exception
            return

        async with self._recovery_lock:
            if self._recovering:
                await self._wait_for_recovery()
                if self._recovery_exception is not None:
                    raise RuntimeError("Browser recovery failed") from self._recovery_exception
                return

            self._recovering = True
            self._recovery_exception = None
            self._recovery_event.clear()
            old_generation = self._browser_generation
            new_generation = old_generation + 1
            self._browser_generation = new_generation
            self._browser_restart_count += 1

            self._diagnostics.record(
                source_key=source_key or "unknown",
                event="browser_recovery_start",
                operation=trigger,
                url=url,
                message=str(exception),
                fatal_browser=True,
                include_memory=True,
                extra={
                    "old_generation": old_generation,
                    "new_generation": new_generation,
                    "browser_restart_count": self._browser_restart_count,
                    "reset_profile": reset_profile,
                },
            )
            logger.error(
                "Fatal browser error detected; restarting browser "
                "(trigger=%s source=%s generation=%s): %s",
                trigger, source_key or "unknown", old_generation, exception,
            )

            await self._close_browser()

            try:
                if reset_profile:
                    await self._reset_persistent_profile(
                        source_key=source_key, trigger=trigger,
                    )

                await self._launch_browser(generation=new_generation)
                self._diagnostics.record(
                    source_key=source_key or "unknown",
                    event="browser_recovery_complete",
                    operation=trigger,
                    url=url,
                    message="Browser recovery completed.",
                    extra={
                        "browser_generation": self._browser_generation,
                        "reset_profile": reset_profile,
                    },
                )
                logger.info(
                    "Browser recovery complete. Generation=%s reset_profile=%s.",
                    self._browser_generation, reset_profile,
                )
            except Exception as exc:
                self._recovery_exception = exc
                self._diagnostics.record(
                    source_key=source_key or "unknown",
                    event="browser_recovery_failure",
                    operation=trigger,
                    url=url,
                    message=str(exc),
                    fatal_browser=True,
                    include_memory=True,
                )
                raise
            finally:
                self._recovering = False
                self._recovery_event.set()

    async def _reset_persistent_profile(
        self, *, source_key: Optional[str], trigger: str,
    ) -> None:
        profile = Path(self.user_data_dir).expanduser()
        resolved = profile.resolve()
        cwd = Path.cwd().resolve()
        home = Path.home().resolve()
        root = Path(resolved.anchor).resolve()
        if resolved in {cwd, home, root}:
            raise RuntimeError(f"Refusing to reset unsafe browser profile path: {resolved}")

        loop = asyncio.get_running_loop()

        backup_path: Optional[Path] = None
        if profile.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
            backup_path = profile.parent / f"{profile.name}.recovery-backup-{stamp}-{os.getpid()}"
            suffix = 1
            while backup_path.exists():
                backup_path = profile.parent / f"{profile.name}.recovery-backup-{stamp}-{os.getpid()}-{suffix}"
                suffix += 1
            await loop.run_in_executor(None, shutil.move, str(profile), str(backup_path))

        if profile.exists():
            await loop.run_in_executor(None, shutil.rmtree, str(profile), True)

        try:
            profile.mkdir(parents=True, exist_ok=True)
        except Exception:
            if backup_path is not None and not profile.exists():
                await loop.run_in_executor(None, shutil.move, str(backup_path), str(profile))
            raise

        state = self._states.get(source_key or "")
        if state is not None:
            state.last_profile_reset_monotonic = time.monotonic()
            state.profile_reset_count += 1
            state.next_sensor_refresh_monotonic = 0.0

        self._diagnostics.record(
            source_key=source_key or "unknown",
            event="browser_profile_reset",
            operation=trigger,
            url=(state.config.start_url if state is not None else None),
            message="Persistent Chromium profile replaced with a fresh directory.",
            include_memory=True,
            extra={
                "profile": str(profile),
                "profile_reset_count": (state.profile_reset_count if state is not None else None),
            },
        )
        logger.warning(
            "Reset persistent browser profile for %s (trigger=%s)",
            source_key or "unknown", trigger,
        )
        if backup_path is not None:
            with contextlib.suppress(Exception):
                if backup_path.is_dir():
                    await loop.run_in_executor(None, shutil.rmtree, str(backup_path), True)
                else:
                    await loop.run_in_executor(None, backup_path.unlink)

    async def _wait_for_recovery(self) -> None:
        if not self._recovering:
            return
        if self._recovery_event is None:
            return
        await asyncio.wait_for(self._recovery_event.wait(), timeout=120)
        if self._recovery_exception is not None:
            raise RuntimeError("Browser recovery failed") from self._recovery_exception

    def _assert_browser_generation(self, generation: int) -> None:
        if generation != self._browser_generation:
            raise StaleBrowserGeneration(
                f"Browser generation {generation} is stale; current={self._browser_generation}"
            )
        if self._context is None:
            raise RuntimeError("Browser context is unavailable")

    def _is_fatal_exception(self, exc: BaseException) -> bool:
        message = str(exc).lower()
        reason = classify_reason(str(exc))
        return bool(
            is_fatal_browser_reason(reason)
            or "connection closed while reading from the driver" in message
            or "pipe closed by peer" in message
            or "browser context is unavailable" in message
            or "browser context has already emitted its close event" in message
            or "target page, context or browser has been closed" in message
            or "target closed" in message
            or "request context disposed" in message
            or "browser session manager is not running" in message
        )

    @staticmethod
    def _is_playwright_timeout(exc: BaseException) -> bool:
        text = str(exc).lower()
        return "timeout" in text and "exceeded" in text

    # ------------------------------------------------------------------
    # WAF probe gating
    # ------------------------------------------------------------------

    def _is_probe_url(self, state: _SourceState, url: str) -> bool:
        if not state.config.probe_url_patterns:
            return False
        for pattern in state.config.probe_url_patterns:
            if pattern.search(url):
                return True
        return False

    def _prepare_waf_probe(self, state: Optional[_SourceState], url: str) -> bool:
        if state is None or not state.captcha_blocked:
            return False
        if not state.config.hard_block_statuses:
            return False
        if not self._is_probe_url(state, url):
            return False

        now = time.monotonic()
        remaining = state.next_waf_probe_monotonic - now
        if remaining > 0:
            raise WafCooldownActive(state.config.key, remaining)
        if state.waf_probe_in_flight:
            in_flight_age = (
                now - state.last_waf_probe_monotonic
                if state.last_waf_probe_monotonic else None
            )
            if in_flight_age is not None and in_flight_age > PROBE_IN_FLIGHT_MAX_SECONDS:
                logger.warning(
                    "WAF probe #%s in-flight flag self-healed after %.1fs",
                    state.waf_probe_count, in_flight_age,
                )
                self._diagnostics.record(
                    source_key=state.config.key,
                    event="waf_probe_in_flight_self_heal",
                    operation="waf_probe",
                    url=url,
                    message="Cleared stale waf_probe_in_flight flag.",
                    extra={
                        "probe_number": state.waf_probe_count,
                        "in_flight_seconds": round(in_flight_age, 1),
                        "max_in_flight_seconds": PROBE_IN_FLIGHT_MAX_SECONDS,
                        "browser_generation": self._browser_generation,
                    },
                )
                state.waf_probe_in_flight = False
            else:
                raise WafCooldownActive(state.config.key, 1.0)

        source_lock = self._source_locks.get(state.config.key)
        if source_lock is not None and source_lock.locked():
            self._diagnostics.record(
                source_key=state.config.key,
                event="waf_probe_deferred_source_lock",
                operation="waf_probe",
                url=url,
                message="Deferred probe because a sensor/recovery bootstrap holds the source lock.",
                extra={
                    "probe_number": state.waf_probe_count,
                    "defer_seconds": PROBE_RACE_DEFER_SECONDS,
                    "browser_generation": self._browser_generation,
                },
            )
            raise WafCooldownActive(state.config.key, PROBE_RACE_DEFER_SECONDS)

        state.waf_probe_in_flight = True
        state.waf_probe_count += 1
        state.last_waf_probe_monotonic = now
        self._diagnostics.record(
            source_key=state.config.key,
            event="waf_probe_start",
            operation="waf_probe",
            url=url,
            message="Testing whether the source session has recovered after WAF cooldown.",
            extra={
                "probe_number": state.waf_probe_count,
                "failed_probes": state.waf_probe_failure_count,
                "seconds_blocked": round(now - state.waf_episode_started_monotonic, 1)
                if state.waf_episode_started_monotonic else None,
                "browser_generation": self._browser_generation,
                "profile_reset_count": state.profile_reset_count,
            },
        )
        logger.info(
            "WAF probe #%s starting (source=%s blocked_for=%.1fs generation=%s)",
            state.waf_probe_count, state.config.key,
            now - state.waf_episode_started_monotonic if state.waf_episode_started_monotonic else 0.0,
            self._browser_generation,
        )
        return True

    def _record_waf_probe_success(self, state: _SourceState, status: int) -> None:
        now = time.monotonic()
        blocked_for = (
            now - state.waf_episode_started_monotonic
            if state.waf_episode_started_monotonic else None
        )
        state.waf_probe_in_flight = False
        state.last_waf_probe_status = status
        state.waf_probe_success_count += 1
        state.captcha_blocked = False
        state.warm = True
        state.waf_recovery_failure_count = 0
        state.waf_probe_failure_count = 0
        state.waf_soft_recovery_attempted = False
        state.next_waf_probe_monotonic = 0.0
        state.next_recovery_monotonic = 0.0
        state.next_retry_monotonic = 0.0
        state.consecutive_failures = 0
        with state.request_state_lock:
            state.successful_request_revision += 1
            state.last_successful_request_monotonic = now
            state.last_successful_request_operation = "waf_probe"
            state.successful_requests_since_sensor += 1
        self._schedule_next_sensor_refresh(state)
        self._diagnostics.record(
            source_key=state.config.key,
            event="waf_probe_success",
            operation="waf_probe",
            url=state.config.start_url,
            status=status,
            message="Previously blocked session accepted a probe request again.",
            extra={
                "blocked_seconds": round(blocked_for, 1) if blocked_for is not None else None,
                "probe_number": state.waf_probe_count,
                "profile_reset_count": state.profile_reset_count,
                "browser_generation": self._browser_generation,
            },
        )
        logger.info(
            "WAF probe succeeded after %.1fs (source=%s probe #%s generation=%s)",
            blocked_for if blocked_for is not None else 0.0,
            state.config.key, state.waf_probe_count, self._browser_generation,
        )
        state.waf_episode_started_monotonic = 0.0
        state.waf_probe_in_flight = False

    def _record_waf_probe_failure(self, state: _SourceState, status: int) -> None:
        now = time.monotonic()
        state.waf_probe_in_flight = False
        state.last_waf_probe_status = status
        state.waf_probe_failure_count += 1
        exponent = max(0, state.waf_probe_failure_count - 1)
        delay = min(
            state.config.waf_probe_initial_seconds
            * (state.config.waf_probe_backoff_multiplier ** exponent),
            state.config.waf_probe_max_seconds,
        )
        state.next_waf_probe_monotonic = now + delay
        state.next_recovery_monotonic = state.next_waf_probe_monotonic
        state.next_retry_monotonic = state.next_waf_probe_monotonic
        self._diagnostics.record(
            source_key=state.config.key,
            event="waf_probe_failure",
            operation="waf_probe",
            url=state.config.start_url,
            status=status,
            message="Probe was still blocked; retaining the session for another cooldown test.",
            extra={
                "probe_number": state.waf_probe_count,
                "failed_probes": state.waf_probe_failure_count,
                "next_probe_seconds": delay,
                "profile_reset_count": state.profile_reset_count,
                "browser_generation": self._browser_generation,
            },
        )
        logger.warning(
            "WAF probe #%s still blocked (source=%s status=%s); retry in %.1fs",
            state.waf_probe_count, state.config.key, status, delay,
        )

    # ------------------------------------------------------------------
    # Raw request path
    # ------------------------------------------------------------------

    async def _do_request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Dict[str, str]],
        headers: Optional[Dict[str, str]],
        data: Optional[Any],
        timeout_ms: Optional[float],
        max_redirects: Optional[int],
    ) -> RawHttpResult:
        await self._wait_for_recovery()

        source_key = self._source_key_from_url(url) or ""
        raw_lock = (
            self._raw_request_locks.get(source_key)
            if source_key and self.sources.get(source_key, SourceProfile("", "")).serialize_requests
            else None
        )

        for attempt in range(BROWSER_REQUEST_RETRIES):
            generation = self._browser_generation
            call_started = time.monotonic()
            response = None
            body = b""
            probe_attempt = False
            try:
                self._assert_browser_generation(generation)
                assert self._request_semaphore is not None
                async with contextlib.AsyncExitStack() as stack:
                    if raw_lock is not None:
                        await stack.enter_async_context(raw_lock)
                    state = self._states.get(source_key) if source_key else None
                    probe_attempt = self._prepare_waf_probe(state, url)
                    await stack.enter_async_context(self._request_semaphore)
                    request_ctx = self._context.request  # type: ignore[union-attr]
                    kwargs: Dict[str, Any] = {
                        "params": params,
                        "headers": headers,
                        "timeout": timeout_ms,
                    }
                    if method.upper() == "GET":
                        if max_redirects is not None:
                            kwargs["max_redirects"] = max_redirects
                        response = await request_ctx.get(url, **kwargs)
                    else:
                        kwargs["data"] = data
                        response = await request_ctx.post(url, **kwargs)
                    body = await response.body()

                response_preview: Optional[str] = None
                if not response.ok and body:
                    try:
                        response_preview = body.decode("utf-8", "replace")[:FAILED_RESPONSE_PREVIEW_CHARS]
                    except Exception:
                        response_preview = None

                self._call_audit.record(
                    source_key=source_key or "unknown",
                    operation=f"request_{method.lower()}",
                    method=method,
                    url=url,
                    started_monotonic=call_started,
                    status=response.status,
                    ok=response.ok,
                    response_url=response.url,
                    request_params=params,
                    request_headers=headers,
                    request_body=data,
                    response_bytes=len(body),
                    response_preview=response_preview,
                    browser_generation=generation,
                    attempt=attempt + 1,
                )

                self._assert_browser_generation(generation)

                state = self._states.get(source_key) if source_key else None
                if state is not None:
                    if response.status in state.config.waf_block_statuses:
                        self._handle_waf_block(
                            state,
                            status=response.status,
                            body_text=body.decode("utf-8", "ignore"),
                            url=url,
                            operation=f"request_{method.lower()}",
                            response_headers=dict(response.headers),
                        )
                        if probe_attempt and response.status in state.config.hard_block_statuses:
                            self._record_waf_probe_failure(state, response.status)
                        else:
                            state.waf_probe_in_flight = False
                    elif 200 <= response.status < 400:
                        if probe_attempt:
                            self._record_waf_probe_success(state, response.status)
                        else:
                            state.warm = True
                            state.captcha_blocked = False
                            state.consecutive_failures = 0
                            state.block_count = 0
                            state.waf_recovery_failure_count = 0
                            state.next_recovery_monotonic = 0.0
                            with state.request_state_lock:
                                state.successful_request_revision += 1
                                state.last_successful_request_monotonic = time.monotonic()
                                state.last_successful_request_operation = f"request_{method.lower()}"
                                state.successful_requests_since_sensor += 1

                return RawHttpResult(
                    status=response.status,
                    headers=dict(response.headers),
                    body=body,
                    ok=response.ok,
                    url=response.url,
                )
            except StaleBrowserGeneration as exc:
                state = self._states.get(source_key) if source_key else None
                if state is not None and probe_attempt:
                    state.waf_probe_in_flight = False
                self._call_audit.record(
                    source_key=source_key or "unknown",
                    operation=f"request_{method.lower()}",
                    method=method,
                    url=url,
                    started_monotonic=call_started,
                    status=(response.status if response is not None else None),
                    ok=(response.ok if response is not None else None),
                    response_url=(response.url if response is not None else None),
                    request_params=params,
                    request_headers=headers,
                    request_body=data,
                    response_bytes=(len(body) if response is not None else None),
                    browser_generation=generation,
                    attempt=attempt + 1,
                    error=exc,
                )
                if attempt + 1 < BROWSER_REQUEST_RETRIES:
                    await self._wait_for_recovery()
                    continue
                raise
            except Exception as exc:
                state = self._states.get(source_key) if source_key else None
                is_timeout = self._is_playwright_timeout(exc)
                is_cooldown = isinstance(exc, WafCooldownActive)
                treat_as_block = (
                    state is not None
                    and is_timeout
                    and bool(state.config.hard_block_statuses)
                )
                if treat_as_block:
                    state.timeout_block_count += 1
                    self._handle_waf_block(
                        state,
                        status=0,
                        body_text=str(exc),
                        url=url,
                        operation=f"request_{method.lower()}_timeout",
                        hard_block=True,
                    )
                    if probe_attempt:
                        self._record_waf_probe_failure(state, status=0)
                if state is not None and probe_attempt:
                    state.waf_probe_in_flight = False
                fatal = self._is_fatal_exception(exc)
                if not is_cooldown:
                    self._call_audit.record(
                        source_key=source_key or "unknown",
                        operation=f"request_{method.lower()}",
                        method=method,
                        url=url,
                        started_monotonic=call_started,
                        status=(response.status if response is not None else None),
                        ok=(response.ok if response is not None else False),
                        response_url=(response.url if response is not None else None),
                        request_params=params,
                        request_headers=headers,
                        request_body=data,
                        response_bytes=(len(body) if response is not None else None),
                        browser_generation=generation,
                        attempt=attempt + 1,
                        error=exc,
                    )
                    self._diagnostics.record(
                        source_key=source_key or "unknown",
                        event="request_exception",
                        operation=f"request_{method.lower()}",
                        url=url,
                        message=str(exc),
                        fatal_browser=fatal,
                        include_memory=fatal,
                    )
                if fatal and attempt + 1 < BROWSER_REQUEST_RETRIES:
                    await self._recover_browser(
                        trigger=f"request_{method.lower()}",
                        source_key=source_key or None,
                        exception=exc,
                        url=url,
                    )
                    continue
                raise

        raise RuntimeError("Browser request retry loop exhausted")

    def _source_key_from_url(self, url: str) -> Optional[str]:
        """Best-effort mapping from a URL host to a source key.

        Matches the host against every source's `start_url` host and
        returns the key of the longest match. Sources with overlapping
        hosts should disambiguate by their start URL path; this function
        only compares hosts.
        """
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            return None
        if not host:
            return None

        best_key: Optional[str] = None
        best_len = 0
        for key, profile in self.sources.items():
            try:
                source_host = (urlparse(profile.start_url).hostname or "").lower()
            except Exception:
                continue
            if not source_host:
                continue
            if host == source_host or host.endswith("." + source_host):
                if len(source_host) > best_len:
                    best_key = key
                    best_len = len(source_host)
        return best_key

    # ------------------------------------------------------------------
    # Cookie helpers
    # ------------------------------------------------------------------

    async def _get_context_cookies(
        self, state: Optional[_SourceState] = None,
    ) -> list[dict[str, Any]]:
        for attempt in range(BROWSER_REQUEST_RETRIES):
            await self._wait_for_recovery()
            generation = self._browser_generation
            try:
                if self._context is None:
                    raise RuntimeError("Browser context is unavailable")
                if self._context_close_observed:
                    raise RuntimeError("Browser context has already emitted its close event")

                cookies = await self._bounded(
                    self._context.cookies(),
                    timeout=COOKIE_READ_TIMEOUT_SECONDS,
                    label="context_cookies",
                    source_key=state.config.key if state is not None else None,
                )
                self._assert_browser_generation(generation)
                return cookies
            except StaleBrowserGeneration:
                if attempt + 1 >= BROWSER_REQUEST_RETRIES:
                    raise
                await self._wait_for_recovery()
            except Exception as exc:
                if not self._is_fatal_exception(exc):
                    raise
                if attempt + 1 >= BROWSER_REQUEST_RETRIES:
                    raise

                source_key = state.config.key if state is not None else None
                await self._recover_browser(
                    trigger="context_cookie_read",
                    source_key=source_key,
                    exception=exc,
                    url=state.config.start_url if state is not None else None,
                )

        raise RuntimeError("Context cookie read retry loop exhausted")

    async def _get_cookie_value(self, domain_substring: str, name: str) -> Optional[str]:
        await self._wait_for_recovery()
        state = self._state_for_domain(domain_substring)
        self._assert_browser_generation(self._browser_generation)

        cookies = await self._get_context_cookies(state)
        value = next(
            (
                cookie.get("value")
                for cookie in cookies
                if domain_substring in cookie.get("domain", "")
                and cookie.get("name") == name
            ),
            None,
        )
        if value:
            return value
        if state is None:
            return None

        await self._ensure_source_session(state)
        cookies = await self._get_context_cookies(state)
        return next(
            (
                cookie.get("value")
                for cookie in cookies
                if domain_substring in cookie.get("domain", "")
                and cookie.get("name") == name
            ),
            None,
        )

    def _state_for_domain(self, domain_substring: str) -> Optional[_SourceState]:
        needle = domain_substring.lower()
        for state in self._states.values():
            host = urlparse(state.config.start_url).hostname or ""
            if needle in host.lower() or needle in state.config.start_url.lower():
                return state
        return None

    # ------------------------------------------------------------------
    # Session bootstrap
    # ------------------------------------------------------------------

    async def _ensure_source_session(
        self,
        state: _SourceState,
        *,
        force: bool = False,
        clear_state: bool = False,
    ) -> None:
        lock = self._source_locks[state.config.key]
        async with lock:
            if not force and state.warm and not state.captcha_blocked:
                if await self._has_useful_session_cookie(state):
                    return

            sensor_visit = (
                force
                or state.config.sensor_refresh_interval_seconds is not None
            )

            for attempt in range(1, state.config.max_navigation_attempts + 1):
                generation = self._browser_generation
                renderer_used = False
                sensor_started = time.monotonic() if sensor_visit else 0.0
                if sensor_visit:
                    with state.request_state_lock:
                        state.sensor_attempt_count += 1
                        state.last_sensor_attempt_monotonic = sensor_started
                try:
                    await self._wait_for_recovery()
                    generation = self._browser_generation
                    self._assert_browser_generation(generation)
                    assert self._context is not None

                    if clear_state:
                        try:
                            await asyncio.wait_for(
                                self._clear_source_state(state),
                                timeout=SITE_STATE_CLEAR_TIMEOUT_SECONDS,
                            )
                        except asyncio.TimeoutError:
                            logger.warning(
                                "Timed out clearing source state for %s after %.1fs",
                                state.config.key, SITE_STATE_CLEAR_TIMEOUT_SECONDS,
                            )
                            self._diagnostics.record(
                                source_key=state.config.key,
                                event="source_state_clear_timeout",
                                operation="clear_source_state",
                                url=state.config.start_url,
                                message="clear_source_state exceeded its bounded timeout.",
                                extra={
                                    "browser_generation": generation,
                                    "timeout_seconds": SITE_STATE_CLEAR_TIMEOUT_SECONDS,
                                },
                            )

                    if not sensor_visit:
                        await self._api_bootstrap(state, generation, attempt)

                    if sensor_visit or not await self._has_useful_session_cookie(state):
                        await self._renderer_bootstrap(
                            state, generation, attempt, sensor_visit=sensor_visit,
                        )
                        renderer_used = True

                    state.warm = True
                    state.captcha_blocked = False
                    state.block_count = 0
                    state.page = None
                    state.page_generation = 0
                    state.last_refresh_monotonic = time.monotonic()
                    state.next_retry_monotonic = 0.0
                    state.consecutive_failures = 0
                    cookie_names: Optional[List[str]] = None
                    if renderer_used:
                        state.last_real_page_monotonic = state.last_refresh_monotonic
                        self._schedule_next_sensor_refresh(state)
                        with state.request_state_lock:
                            state.sensor_success_count += 1
                            state.sensor_consecutive_failures = 0
                            state.last_sensor_success_monotonic = state.last_refresh_monotonic
                            state.last_sensor_duration_ms = (
                                round((time.monotonic() - sensor_started) * 1000, 1)
                                if sensor_started else None
                            )
                            state.successful_requests_since_sensor = 0
                        cookie_names = await self._source_cookie_names(state)
                    self._diagnostics.record(
                        source_key=state.config.key,
                        event="lazy_session_bootstrap_success",
                        operation="ensure_source_session",
                        url=state.config.start_url,
                        message="Source session bootstrapped; keeper page remains alive.",
                        extra={
                            "browser_generation": generation,
                            "renderer_fallback": renderer_used,
                            "forced": force,
                            "state_cleared": clear_state,
                            "source_cookie_names": cookie_names,
                            "keeper_page_open": self._keeper_page_is_open(),
                        },
                    )
                    return

                except StaleBrowserGeneration:
                    if attempt == state.config.max_navigation_attempts:
                        raise
                    await self._wait_for_recovery()
                except Exception as exc:
                    fatal = self._is_fatal_exception(exc)
                    if sensor_visit:
                        with state.request_state_lock:
                            state.sensor_failure_count += 1
                            state.sensor_consecutive_failures += 1
                            state.last_sensor_failure_monotonic = time.monotonic()
                            state.last_sensor_duration_ms = (
                                round((time.monotonic() - sensor_started) * 1000, 1)
                                if sensor_started else None
                            )
                    state.warm = False
                    state.captcha_blocked = self._contains_challenge(
                        str(exc), state.config.start_url,
                    )
                    state.page = None
                    state.page_generation = 0
                    state.consecutive_failures += 1
                    state.next_retry_monotonic = time.monotonic() + self._retry_delay(state)
                    self._diagnostics.record(
                        source_key=state.config.key,
                        event="lazy_session_bootstrap_failure",
                        operation="ensure_source_session",
                        url=state.config.start_url,
                        message=str(exc),
                        fatal_browser=fatal,
                        include_memory=fatal,
                        extra={
                            "attempt": attempt,
                            "browser_generation": generation,
                            "forced": force,
                            "sensor_consecutive_failures": state.sensor_consecutive_failures,
                        },
                    )

                    renderer_crash = "renderer crashed during real-page visit" in str(exc).lower()
                    if fatal:
                        await self._recover_browser(
                            trigger="lazy_session_bootstrap",
                            source_key=state.config.key,
                            exception=exc,
                            url=state.config.start_url,
                        )
                        continue
                    if renderer_crash and sensor_visit and state.captcha_blocked:
                        await self._recover_browser(
                            trigger="sensor_renderer_crash",
                            source_key=state.config.key,
                            exception=exc,
                            url=state.config.start_url,
                        )
                        continue

                    if attempt < state.config.max_navigation_attempts:
                        await asyncio.sleep(min(0.75 * attempt, 1.5))
                        continue
                    raise

            raise RuntimeError(f"Unable to bootstrap {state.config.key}")

    async def _api_bootstrap(
        self, state: _SourceState, generation: int, attempt: int,
    ) -> None:
        assert self._context is not None
        assert self._request_semaphore is not None
        started = time.monotonic()
        try:
            async with self._request_semaphore:
                response = await self._context.request.get(
                    state.config.start_url,
                    timeout=int(state.config.navigation_timeout_seconds * 1000),
                )
                text = await response.text()
        except Exception as exc:
            self._call_audit.record(
                source_key=state.config.key,
                operation="session_bootstrap",
                method="GET",
                url=state.config.start_url,
                started_monotonic=started,
                browser_generation=generation,
                attempt=attempt,
                error=exc,
            )
            raise

        preview = None
        if not response.ok and text:
            preview = text[:FAILED_RESPONSE_PREVIEW_CHARS]

        self._call_audit.record(
            source_key=state.config.key,
            operation="session_bootstrap",
            method="GET",
            url=state.config.start_url,
            started_monotonic=started,
            status=response.status,
            ok=response.ok,
            response_url=response.url,
            response_bytes=len(text.encode("utf-8", "replace")),
            response_preview=preview,
            browser_generation=generation,
            attempt=attempt,
        )
        self._assert_browser_generation(generation)

        if response.status in state.config.waf_block_statuses:
            if self._contains_challenge(text, response.url):
                self._mark_challenge(state)
                raise RuntimeError(f"Challenge detected for {state.config.key}")
            state.warm = False
            raise RuntimeError(
                f"HTTP {response.status} while bootstrapping {state.config.key}"
            )

    @staticmethod
    async def _abort_heavy_resources(route) -> None:
        try:
            if route.request.resource_type in {"image", "media", "font"}:
                await route.abort()
            else:
                await route.continue_()
        except Exception:
            pass

    async def _renderer_bootstrap(
        self,
        state: _SourceState,
        generation: int,
        attempt: int,
        *,
        sensor_visit: bool,
    ) -> None:
        assert self._context is not None
        assert self._temp_page_semaphore is not None
        page: Optional[Page] = None
        crashed: List[bool] = []

        def _on_crash(p: Page, s: _SourceState = state, g: int = generation) -> None:
            crashed.append(True)
            self._on_page_crash(s, p, g)

        def _crash_error() -> RuntimeError:
            return RuntimeError(
                f"Renderer crashed during real-page visit for {state.config.key}"
            )

        try:
            async with self._temp_page_semaphore:
                page = await self._bounded(
                    self._context.new_page(),
                    timeout=PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
                    label="new_page",
                    source_key=state.config.key,
                )
                page.on("crash", _on_crash)
                if sensor_visit:
                    await self._bounded(
                        page.route("**/*", self._abort_heavy_resources),
                        timeout=PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
                        label="route_heavy_resources",
                        source_key=state.config.key,
                    )
                try:
                    navigation_started = time.monotonic()
                    try:
                        navigation_response = await page.goto(
                            state.config.start_url,
                            wait_until="commit",
                            timeout=int(state.config.navigation_timeout_seconds * 1000),
                        )
                    except Exception as nav_exc:
                        self._call_audit.record(
                            source_key=state.config.key,
                            operation="session_bootstrap_navigation",
                            method="GET",
                            url=state.config.start_url,
                            started_monotonic=navigation_started,
                            browser_generation=generation,
                            attempt=attempt,
                            error=nav_exc,
                        )
                        raise
                    nav_status = (
                        navigation_response.status
                        if navigation_response is not None else None
                    )
                    self._call_audit.record(
                        source_key=state.config.key,
                        operation="session_bootstrap_navigation",
                        method="GET",
                        url=state.config.start_url,
                        started_monotonic=navigation_started,
                        status=nav_status,
                        ok=True,
                        response_url=page.url,
                        browser_generation=generation,
                        attempt=attempt,
                    )
                    self._assert_browser_generation(generation)
                    if nav_status in state.config.waf_block_statuses:
                        raise RuntimeError(
                            f"HTTP {nav_status} on renderer bootstrap for {state.config.key}"
                        )

                    if sensor_visit:
                        await self._emit_sensor_activity(page, source_key=state.config.key)
                    else:
                        await page.wait_for_timeout(int(LAZY_BOOTSTRAP_SETTLE_SECONDS * 1000))

                    if crashed:
                        raise _crash_error()
                    self._assert_browser_generation(generation)
                    snapshot = await self._page_snapshot(page)
                    if crashed:
                        raise _crash_error()
                    if self._contains_challenge(snapshot, page.url):
                        self._mark_challenge(state)
                        raise RuntimeError(f"Challenge detected for {state.config.key}")
                except Exception as exc:
                    if crashed and not str(exc).startswith("Renderer crashed"):
                        raise _crash_error() from exc
                    raise
        finally:
            await self._safe_close_page(page, label=state.config.key)

    async def _emit_sensor_activity(self, page: Page, *, source_key: str) -> None:
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("load", timeout=8000)
        width = int(self.viewport.get("width", 1366))
        height = int(self.viewport.get("height", 850))
        for _ in range(4):
            await self._bounded(
                page.mouse.move(
                    random.randint(80, max(81, width - 80)),
                    random.randint(80, max(81, height - 80)),
                    steps=random.randint(8, 20),
                ),
                timeout=PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
                label="mouse_move",
                source_key=source_key,
            )
            await page.wait_for_timeout(random.randint(200, 600))
        await self._bounded(
            page.mouse.wheel(0, random.randint(200, 500)),
            timeout=PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
            label="mouse_wheel",
            source_key=source_key,
        )
        await page.wait_for_timeout(3000)

    async def _source_cookie_names(self, state: _SourceState) -> List[str]:
        try:
            assert self._context is not None
            host = (urlparse(state.config.start_url).hostname or "").lower()
            base = host[4:] if host.startswith("www.") else host
            cookies = await asyncio.wait_for(
                self._context.cookies(), timeout=COOKIE_READ_TIMEOUT_SECONDS,
            )
            return sorted(
                {
                    str(cookie.get("name"))
                    for cookie in cookies
                    if base and base in str(cookie.get("domain", "")).lower()
                }
            )
        except Exception:
            return []

    async def _clear_source_state(self, state: _SourceState) -> None:
        assert self._context is not None
        host = (urlparse(state.config.start_url).hostname or "").lower()
        base = host[4:] if host.startswith("www.") else host
        pattern = re.compile(rf"(^|\.){re.escape(base)}$")

        try:
            await asyncio.wait_for(
                self._context.clear_cookies(domain=pattern),
                timeout=PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "clear_cookies(domain=%s) exceeded %.1fs; skipping",
                pattern.pattern, PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
            )
        except TypeError:
            cookies = await self._bounded(
                self._context.cookies(),
                timeout=COOKIE_READ_TIMEOUT_SECONDS,
                label="context_cookies",
                source_key=state.config.key,
            )
            keep = [c for c in cookies if not pattern.search(str(c.get("domain", "")).lower())]
            await asyncio.wait_for(
                self._context.clear_cookies(),
                timeout=PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
            )
            if keep:
                await asyncio.wait_for(
                    self._context.add_cookies(keep),
                    timeout=PLAYWRIGHT_CALL_TIMEOUT_SECONDS,
                )

        origins = sorted({f"https://{host}", f"https://{base}"})
        storage_cleared = await self._clear_origin_storage(origins)
        self._diagnostics.record(
            source_key=state.config.key,
            event="source_state_cleared",
            operation="clear_source_state",
            url=state.config.start_url,
            message="Cleared source cookies and origin storage before forced re-bootstrap.",
            extra={"origins": origins, "origin_storage_cleared": storage_cleared},
        )

    async def _clear_origin_storage(self, origins: List[str]) -> bool:
        assert self._context is not None
        page = self._keeper_page if self._keeper_page_is_open() else None
        temp_page: Optional[Page] = None
        session = None
        try:
            if page is None:
                page = temp_page = await asyncio.wait_for(
                    self._context.new_page(),
                    timeout=CDP_OPERATION_TIMEOUT_SECONDS,
                )
            session = await asyncio.wait_for(
                self._context.new_cdp_session(page),
                timeout=CDP_OPERATION_TIMEOUT_SECONDS,
            )
            for origin in origins:
                await asyncio.wait_for(
                    session.send(
                        "Storage.clearDataForOrigin",
                        {"origin": origin, "storageTypes": "all"},
                    ),
                    timeout=CDP_OPERATION_TIMEOUT_SECONDS,
                )
            return True
        except Exception as exc:
            logger.warning("Origin storage clear failed for %s: %s", origins, exc)
            return False
        finally:
            if session is not None:
                with contextlib.suppress(Exception):
                    await session.detach()
            if temp_page is not None:
                await self._safe_close_page(temp_page, label="cdp-temp-page")

    async def _has_useful_session_cookie(self, state: _SourceState) -> bool:
        required_names = state.config.required_session_cookies
        if not required_names:
            return True

        cookies = await self._get_context_cookies(state)
        host = (urlparse(state.config.start_url).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return any(
            cookie.get("name") in required_names
            and host in cookie.get("domain", "").lower().lstrip(".")
            and bool(cookie.get("value"))
            for cookie in cookies
        )

    async def _page_snapshot(self, page: Page) -> str:
        with contextlib.suppress(Exception):
            return (await page.locator("body").inner_text(timeout=2000))[:12000]
        return page.url

    def _contains_challenge(self, text: str, url: str) -> bool:
        lower_url = (url or "").lower()
        lower_text = (text or "").lower()

        if any(
            token in lower_url
            for token in (
                "/captcha", "captcha.", "px-captcha", "are-you-human",
                "/challenge", "access-denied", "blocked",
            )
        ):
            return True

        return any(
            token in lower_text
            for token in (
                "px-captcha", "datadome", "perimeterx", "are-you-human",
                "press & hold", "verify you are human", "verify you're human",
                "access denied", "temporarily blocked",
                "checking your browser before accessing",
            )
        )

    def _mark_challenge(self, state: _SourceState) -> None:
        state.captcha_blocked = True
        state.warm = False
        state.next_retry_monotonic = time.monotonic() + self._retry_delay(state)
        logger.warning(
            "Challenge detected for %s; session will be retried later.",
            state.config.key,
        )

    def _mark_possible_challenge(self, state: _SourceState, text: str) -> None:
        if self._contains_challenge(text, state.config.start_url):
            self._mark_challenge(state)

    # ------------------------------------------------------------------
    # WAF block handling
    # ------------------------------------------------------------------

    def _handle_waf_block(
        self,
        state: _SourceState,
        *,
        status: int,
        body_text: str,
        url: str,
        operation: str,
        response_headers: Optional[Dict[str, str]] = None,
        hard_block: Optional[bool] = None,
    ) -> None:
        state.block_count += 1
        self._mark_possible_challenge(state, body_text)
        if hard_block is None:
            hard_block = status in state.config.hard_block_statuses
        if hard_block:
            state.warm = False
            state.captcha_blocked = True
            now = time.monotonic()
            if not state.waf_episode_started_monotonic:
                state.waf_episode_started_monotonic = now
                state.waf_probe_count = 0
                state.waf_probe_failure_count = 0
                state.waf_soft_recovery_attempted = False
                self._schedule_fresh_identity_probe(state)
            state.next_waf_probe_monotonic = now + state.config.waf_probe_initial_seconds
            state.next_recovery_monotonic = state.next_waf_probe_monotonic
            state.next_retry_monotonic = state.next_waf_probe_monotonic

        now = time.monotonic()
        if now - state.last_block_diag_monotonic < BLOCK_DIAGNOSTIC_MIN_INTERVAL_SECONDS:
            return
        state.last_block_diag_monotonic = now
        preview = body_text[:1000]
        message = (
            f"HTTP {status} block: {preview}" if status
            else f"request timeout treated as WAF block: {preview}"
        )
        self._diagnostics.record(
            source_key=state.config.key,
            event="source_block_failure",
            operation=operation,
            url=url,
            status=status,
            message=message,
            extra={
                "response_headers": self._block_header_summary(response_headers),
                "body_chars": len(body_text),
                "consecutive_blocks": state.block_count,
                "hard_block_override": hard_block,
                "seconds_since_real_page": (
                    round(now - state.last_real_page_monotonic, 1)
                    if state.last_real_page_monotonic else None
                ),
            },
        )

    @staticmethod
    def _block_header_summary(headers: Optional[Dict[str, str]]) -> Dict[str, Any]:
        summary: Dict[str, Any] = {}
        for key, value in (headers or {}).items():
            lower = key.lower()
            if lower == "set-cookie":
                summary[lower] = [
                    line.split("=", 1)[0].strip()
                    for line in str(value).splitlines()
                    if line.strip()
                ]
            elif lower in {"content-type", "content-length"} or lower.startswith(BLOCK_HEADER_PREFIXES):
                summary[lower] = str(value)[:300]
        return summary

    def _schedule_next_sensor_refresh(self, state: _SourceState) -> None:
        interval = state.config.sensor_refresh_interval_seconds
        if interval is None:
            return
        state.next_sensor_refresh_monotonic = (
            time.monotonic() + interval * random.uniform(0.8, 1.2)
        )

    def _retry_delay(self, state: _SourceState) -> float:
        exponent = max(0, state.consecutive_failures - 1)
        return min(
            state.config.retry_interval_seconds * (2 ** exponent),
            state.config.max_retry_backoff_seconds,
        )

    def _on_page_crash(self, state: _SourceState, page: Page, generation: int) -> None:
        if generation != self._browser_generation:
            logger.debug("Ignoring stale page crash for %s", state.config.key)
            return
        if state.page is not page and state.page is not None:
            logger.debug("Ignoring stale page crash for %s", state.config.key)
            return

        logger.error(
            "Page crashed for %s (generation=%s); lazy session will be rebuilt on demand",
            state.config.key, generation,
        )
        state.page = None
        state.page_generation = 0
        state.page_last_used_monotonic = 0.0
        state.warm = False
        state.next_retry_monotonic = time.monotonic() + self._retry_delay(state)
        self._diagnostics.record(
            source_key=state.config.key,
            event="page_crash_detected",
            operation="page_crash_handler",
            url=state.config.start_url,
            message="Temporary bootstrap page renderer crashed.",
            fatal_browser=False,
            include_memory=True,
            extra={"browser_generation": generation},
        )

    # ------------------------------------------------------------------
    # Refresh loop + watchdog
    # ------------------------------------------------------------------

    async def _refresh_loop(self) -> None:
        while True:
            self._refresh_loop_heartbeat = time.monotonic()
            now = time.monotonic()
            for state in self._states.values():
                if state.page is not None:
                    try:
                        if state.page.is_closed():
                            state.page = None
                            state.page_generation = 0
                            state.page_last_used_monotonic = 0.0
                        elif (
                            state.page_last_used_monotonic > 0
                            and now - state.page_last_used_monotonic >= BROWSER_RENDERER_PAGE_IDLE_SECONDS
                            and not self._source_locks[state.config.key].locked()
                        ):
                            async with self._source_locks[state.config.key]:
                                page = state.page
                                state.page = None
                                state.page_generation = 0
                                state.page_last_used_monotonic = 0.0
                                if page is not None:
                                    await self._safe_close_page(page, label=state.config.key)
                    except Exception:
                        state.page = None
                        state.page_generation = 0
                        state.page_last_used_monotonic = 0.0

                await self._process_source_recovery(state)
            await asyncio.sleep(0.25)

    def _watchdog_thread_main(self) -> None:
        stall_episodes = 0
        while not self._stopping.wait(RECOVERY_WATCHDOG_INTERVAL_SECONDS):
            if not self._ready.is_set():
                continue
            heartbeat = self._refresh_loop_heartbeat
            if not heartbeat:
                continue
            age = time.monotonic() - heartbeat
            if age < RECOVERY_WATCHDOG_TIMEOUT_SECONDS:
                if stall_episodes:
                    logger.info(
                        "Browser loop heartbeat recovered after %d stall episode(s)",
                        stall_episodes,
                    )
                    stall_episodes = 0
                continue

            responsive = self._probe_loop_responsive(timeout=5.0)
            locked_locks = [
                key for key, lock in self._source_locks.items() if lock.locked()
            ]
            probe_in_flight = [
                key for key, state in self._states.items() if state.waf_probe_in_flight
            ]
            logger.error(
                "WATCHDOG: browser loop heartbeat stale for %.1fs "
                "(generation=%s recovering=%s responsive=%s locked_source_locks=%s "
                "probe_in_flight=%s stall_episodes=%s)",
                age, self._browser_generation, self._recovering, responsive,
                locked_locks, probe_in_flight, stall_episodes,
            )
            self._diagnostics.record(
                source_key="unknown",
                event="recovery_watchdog_stall",
                operation="watchdog_thread",
                url=None,
                message="Browser loop heartbeat has not advanced within the watchdog window.",
                include_memory=True,
                extra={
                    "browser_generation": self._browser_generation,
                    "recovering": self._recovering,
                    "heartbeat_age_seconds": round(age, 1),
                    "loop_responsive": responsive,
                    "locked_source_locks": locked_locks,
                    "probe_in_flight": probe_in_flight,
                    "stall_episodes": stall_episodes,
                },
            )
            stall_episodes += 1

            if (
                WATCHDOG_EXIT_ON_STALL
                and stall_episodes >= WATCHDOG_STALL_EPISODES_BEFORE_EXIT
            ):
                logger.critical(
                    "WATCHDOG: browser loop has been stalled for %d consecutive "
                    "checks (%.1fs, responsive=%s); killing the process",
                    stall_episodes, age, responsive,
                )
                os.kill(os.getpid(), _signal.SIGKILL)
                return

    def _probe_loop_responsive(self, timeout: float) -> bool:
        loop = self._loop
        if loop is None or loop.is_closed():
            return False
        done = threading.Event()
        try:
            loop.call_soon_threadsafe(done.set)
        except RuntimeError:
            return False
        return done.wait(timeout=timeout)

    # ------------------------------------------------------------------
    # Sensor refresh loop
    # ------------------------------------------------------------------

    async def _sensor_refresh_loop(self) -> None:
        while True:
            now = time.monotonic()
            for key, profile in self.sources.items():
                interval = profile.sensor_refresh_interval_seconds
                if interval is None:
                    continue
                state = self._states.get(key)
                if state is None or self._recovering:
                    continue
                if state.resync_requested.is_set() or state.captcha_blocked:
                    continue
                last_success = state.last_successful_request_monotonic
                if last_success and (now - last_success) < interval:
                    continue
                if now < state.next_retry_monotonic:
                    continue
                if now < state.next_sensor_refresh_monotonic:
                    continue
                try:
                    logger.info(
                        "Starting periodic sensor refresh for %s (generation=%s)",
                        key, self._browser_generation,
                    )
                    if self._recovering or state.resync_requested.is_set() or state.captcha_blocked:
                        continue
                    await asyncio.wait_for(
                        self._ensure_source_session(state, force=True),
                        timeout=60.0,
                    )
                    logger.info(
                        "Periodic sensor refresh succeeded for %s (generation=%s)",
                        key, self._browser_generation,
                    )
                except asyncio.TimeoutError:
                    failures = max(1, state.sensor_consecutive_failures)
                    backoff = min(300.0, 20.0 * (2 ** (failures - 1)))
                    retry_at = time.monotonic() + backoff
                    state.next_sensor_refresh_monotonic = retry_at
                    logger.warning(
                        "Periodic sensor refresh for %s exceeded its bound "
                        "(consecutive_failures=%s); retry in %.1fs",
                        key, state.sensor_consecutive_failures,
                        max(0.0, retry_at - time.monotonic()),
                    )
                    self._diagnostics.record(
                        source_key=key,
                        event="sensor_refresh_scheduler_failure",
                        operation="periodic_sensor_refresh",
                        url=state.config.start_url,
                        message="Sensor visit exceeded outer bound",
                        fatal_browser=False,
                        include_memory=False,
                        extra={
                            "browser_generation": self._browser_generation,
                            "next_retry_seconds": max(0.0, retry_at - time.monotonic()),
                            "captcha_blocked": state.captcha_blocked,
                            "sensor_consecutive_failures": state.sensor_consecutive_failures,
                        },
                    )
                except Exception as exc:
                    failures = max(1, state.sensor_consecutive_failures)
                    backoff = min(300.0, 20.0 * (2 ** (failures - 1)))
                    retry_at = time.monotonic() + backoff
                    state.next_sensor_refresh_monotonic = retry_at
                    logger.warning(
                        "Periodic real-page refresh failed for %s: %s; retry in %.1fs "
                        "(blocked=%s consecutive_failures=%s)",
                        key, exc, max(0.0, retry_at - time.monotonic()),
                        state.captcha_blocked, state.sensor_consecutive_failures,
                    )
                    self._diagnostics.record(
                        source_key=key,
                        event="sensor_refresh_scheduler_failure",
                        operation="periodic_sensor_refresh",
                        url=state.config.start_url,
                        message=str(exc),
                        fatal_browser=self._is_fatal_exception(exc),
                        include_memory=False,
                        extra={
                            "browser_generation": self._browser_generation,
                            "next_retry_seconds": max(0.0, retry_at - time.monotonic()),
                            "captcha_blocked": state.captcha_blocked,
                            "sensor_consecutive_failures": state.sensor_consecutive_failures,
                        },
                    )
            await asyncio.sleep(0.5)

    # ------------------------------------------------------------------
    # WAF recovery pipeline
    # ------------------------------------------------------------------

    async def _run_waf_recovery_pipeline(self, state: _SourceState) -> None:
        name = state.config.key
        now = time.monotonic()

        if (
            state.waf_probe_failure_count >= state.config.waf_soft_recovery_after_probes
            and not state.waf_soft_recovery_attempted
        ):
            state.waf_soft_recovery_attempted = True
            logger.warning(
                "Starting soft WAF recovery for %s after %s failed probes",
                name, state.waf_probe_failure_count,
            )
            self._diagnostics.record(
                source_key=name,
                event="waf_soft_recovery_start",
                operation="soft_waf_recovery",
                url=state.config.start_url,
                message="Attempting source-only session reset before escalating.",
                extra={
                    "failed_probes": state.waf_probe_failure_count,
                    "browser_generation": self._browser_generation,
                },
            )
            soft_recovery_timeout = max(
                state.config.soft_recovery_min_seconds,
                float(state.config.navigation_timeout_seconds)
                * max(1, state.config.max_navigation_attempts)
                + 45.0,
            )
            try:
                await asyncio.wait_for(
                    self._ensure_source_session(state, force=True, clear_state=True),
                    timeout=soft_recovery_timeout,
                )
            except Exception as exc:
                state.waf_recovery_failure_count += 1
                detail = str(exc) or f"<{type(exc).__name__} with no message>"
                self._diagnostics.record(
                    source_key=name,
                    event="waf_soft_recovery_failure",
                    operation="soft_waf_recovery",
                    url=state.config.start_url,
                    message=detail,
                    fatal_browser=self._is_fatal_exception(exc),
                    include_memory=False,
                    extra={
                        "recovery_failure_count": state.waf_recovery_failure_count,
                        "failed_probes": state.waf_probe_failure_count,
                        "browser_generation": self._browser_generation,
                        "exception_type": type(exc).__name__,
                        "timeout_seconds": soft_recovery_timeout,
                    },
                )
                logger.warning(
                    "Soft WAF recovery failed for %s (%s, timeout=%.1fs): %s",
                    name, type(exc).__name__, soft_recovery_timeout, detail,
                )
            else:
                self._diagnostics.record(
                    source_key=name,
                    event="waf_soft_recovery_complete",
                    operation="soft_waf_recovery",
                    url=state.config.start_url,
                    message="Source-only state reset/real-page visit completed.",
                    extra={"browser_generation": self._browser_generation},
                )
                logger.info("Soft WAF recovery completed for %s", name)

            state.captcha_blocked = True
            state.warm = False
            state.next_waf_probe_monotonic = time.monotonic() + state.config.waf_probe_initial_seconds
            state.next_recovery_monotonic = state.next_waf_probe_monotonic
            state.next_retry_monotonic = state.next_waf_probe_monotonic
            return

        if state.waf_probe_failure_count >= state.config.waf_profile_reset_after_probes:
            since_reset = now - state.last_profile_reset_monotonic
            if since_reset < state.config.profile_reset_cooldown_seconds:
                remaining = state.config.profile_reset_cooldown_seconds - since_reset
                state.next_waf_probe_monotonic = now + min(
                    remaining, state.config.waf_probe_max_seconds,
                )
                state.next_recovery_monotonic = state.next_waf_probe_monotonic
                logger.warning(
                    "Profile reset is cooling down; probe again in %.1fs",
                    max(0.0, state.next_waf_probe_monotonic - now),
                )
                return

            started = time.monotonic()
            logger.warning(
                "Escalating WAF recovery for %s: replacing browser profile "
                "after %s failed probes",
                name, state.waf_probe_failure_count,
            )
            self._diagnostics.record(
                source_key=name,
                event="waf_profile_reset_start",
                operation="profile_reset",
                url=state.config.start_url,
                message="Existing session did not recover; starting fresh browser profile.",
                extra={
                    "failed_probes": state.waf_probe_failure_count,
                    "browser_generation": self._browser_generation,
                    "profile_reset_count": state.profile_reset_count,
                },
            )

            try:
                await self._recover_browser(
                    trigger="waf_profile_reset",
                    source_key=name,
                    exception=RuntimeError(
                        f"{name} HTTP hard-block persisted through probe window"
                    ),
                    url=state.config.start_url,
                    reset_profile=True,
                )
            except Exception as exc:
                state.waf_recovery_failure_count += 1
                state.captcha_blocked = True
                state.warm = False
                state.next_waf_probe_monotonic = time.monotonic() + min(
                    60.0, state.config.waf_probe_initial_seconds,
                )
                state.next_recovery_monotonic = state.next_waf_probe_monotonic
                state.next_retry_monotonic = state.next_waf_probe_monotonic
                logger.warning("Fresh-profile WAF recovery failed for %s: %s", name, exc)
                return

            reset_now = time.monotonic()
            for other in self._states.values():
                other.page = None
                other.page_generation = 0
                other.page_last_used_monotonic = 0.0
                other.warm = False
                other.next_retry_monotonic = 0.0

            state.captcha_blocked = True
            state.waf_episode_started_monotonic = reset_now
            state.waf_probe_count = 0
            state.waf_probe_failure_count = 0
            state.waf_soft_recovery_attempted = False
            state.waf_probe_in_flight = False
            state.next_waf_probe_monotonic = reset_now + state.config.profile_post_reset_probe_seconds
            state.next_recovery_monotonic = state.next_waf_probe_monotonic
            state.next_retry_monotonic = state.next_waf_probe_monotonic
            state.warm = False
            state.block_count = 0
            state.consecutive_failures = 0
            state.waf_recovery_failure_count = 0
            with state.request_state_lock:
                state.pending_resync_serial = None
                state.pending_resync_success_revision = None
                state.force_resync_requested = False
                state.clear_state_requested = False
            state.resync_requested.clear()

            self._diagnostics.record(
                source_key=name,
                event="waf_profile_reset_complete",
                operation="profile_reset",
                url=state.config.start_url,
                message="Fresh browser profile launched; waiting for a probe.",
                extra={
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                    "browser_generation": self._browser_generation,
                    "profile_reset_count": state.profile_reset_count,
                    "next_probe_seconds": state.config.profile_post_reset_probe_seconds,
                },
            )
            logger.info(
                "Fresh profile ready; next probe in %.1fs (generation=%s)",
                state.config.profile_post_reset_probe_seconds,
                self._browser_generation,
            )

    async def _process_source_recovery(self, state: _SourceState) -> None:
        now = time.monotonic()
        name = state.config.key

        if (
            state.config.hard_block_statuses
            and state.captcha_blocked
            and now >= state.next_recovery_monotonic
            and not self._recovering
        ):
            if state.waf_probe_in_flight:
                state.next_recovery_monotonic = now + 5.0
                return

            if state.waf_probe_failure_count >= state.config.waf_soft_recovery_after_probes:
                state.last_forced_resync_monotonic = now
                await self._run_waf_recovery_pipeline(state)
            else:
                state.next_recovery_monotonic = state.next_waf_probe_monotonic
            return

        if not state.resync_requested.is_set():
            return

        state.resync_requested.clear()
        force = state.force_resync_requested
        clear = state.clear_state_requested
        state.force_resync_requested = False
        state.clear_state_requested = False

        try:
            if force:
                with state.request_state_lock:
                    pending_serial = state.pending_resync_serial
                    baseline_revision = state.pending_resync_success_revision
                    current_revision = state.successful_request_revision
                    state.pending_resync_serial = None
                    state.pending_resync_success_revision = None

                if baseline_revision is not None and current_revision > baseline_revision:
                    self._diagnostics.record(
                        source_key=name,
                        event="browser_recovery_skipped_stale",
                        operation="request_resync",
                        url=state.config.start_url,
                        message="Skipped queued forced recovery; a newer success arrived.",
                        extra={
                            "request_serial": pending_serial,
                            "queued_success_revision": baseline_revision,
                            "current_success_revision": current_revision,
                        },
                    )
                    return

                if now < state.next_recovery_monotonic:
                    return
                if now - state.last_forced_resync_monotonic < 30.0:
                    return
                state.last_forced_resync_monotonic = now

                if state.config.hard_block_statuses and (clear or state.captcha_blocked):
                    if state.captcha_blocked:
                        await self._run_waf_recovery_pipeline(state)
                    else:
                        await self._ensure_source_session(state, force=True, clear_state=clear)
                else:
                    await self._ensure_source_session(state, force=True, clear_state=clear)
                    state.next_recovery_monotonic = 0.0
                return

            if now < state.next_retry_monotonic:
                return
            await self._ensure_source_session(state)
        except Exception as exc:
            logger.warning("Session resync failed for %s: %s", name, exc)
            self._diagnostics.record(
                source_key=name,
                event="session_resync_failure",
                operation="request_resync",
                url=state.config.start_url,
                message=str(exc),
                fatal_browser=self._is_fatal_exception(exc),
                include_memory=False,
                extra={"browser_generation": self._browser_generation},
            )

    # ------------------------------------------------------------------
    # Fresh-identity probe
    # ------------------------------------------------------------------

    def _schedule_fresh_identity_probe(self, state: _SourceState) -> None:
        if not state.config.fresh_identity_probe_enabled:
            return
        if state.waf_fresh_probe_attempted:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        state.waf_fresh_probe_attempted = True
        loop.create_task(
            self._probe_fresh_identity(state),
            name=f"fresh-identity-probe-{state.config.key}",
        )

    async def _probe_fresh_identity(self, state: _SourceState) -> None:
        try:
            await asyncio.wait_for(
                self._probe_fresh_identity_inner(state),
                timeout=FRESH_IDENTITY_PROBE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Fresh-identity probe timed out after %.1fs (source=%s)",
                FRESH_IDENTITY_PROBE_TIMEOUT_SECONDS, state.config.key,
            )

    async def _probe_fresh_identity_inner(self, state: _SourceState) -> None:
        started = time.monotonic()
        playwright = self._playwright
        if playwright is None:
            return

        browser = None
        try:
            browser = await asyncio.wait_for(
                playwright.chromium.launch(
                    headless=self.headless,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--disable-ipv6",
                        "--disable-gpu",
                        "--disable-dev-shm-usage",
                    ],
                ),
                timeout=30.0,
            )
            context = await asyncio.wait_for(
                browser.new_context(
                    viewport={"width": 1366, "height": 850}, locale="en-US",
                ),
                timeout=15.0,
            )

            status: Optional[int] = None
            preview: Optional[str] = None
            try:
                response = await asyncio.wait_for(
                    context.request.get(
                        state.config.fresh_identity_probe_url,
                        params=state.config.fresh_identity_probe_params,
                        timeout=10000,
                    ),
                    timeout=15.0,
                )
                status = response.status
                body = await response.body()
                preview = body[:300].decode("utf-8", "replace")
            except Exception as exc:
                logger.warning("Fresh-identity probe: request failed: %s", exc)

            duration_ms = int((time.monotonic() - started) * 1000)

            if status is None:
                outcome = "error"
            elif status in state.config.waf_block_statuses:
                outcome = "blocked"
            elif status in (400, 404) or 200 <= status < 400:
                outcome = "trusted"
            else:
                outcome = f"unexpected_{status}"

            logger.warning(
                "Fresh-identity probe: outcome=%s status=%s duration_ms=%s "
                "(source=%s generation=%s)",
                outcome, status, duration_ms, state.config.key,
                self._browser_generation,
            )
            self._diagnostics.record(
                source_key=state.config.key,
                event="fresh_identity_probe",
                operation="waf_experiment",
                url=state.config.fresh_identity_probe_url,
                status=status,
                message=f"Fresh Chromium probe during block: {outcome}",
                extra={
                    "outcome": outcome,
                    "duration_ms": duration_ms,
                    "browser_generation": self._browser_generation,
                    "body_preview": preview,
                },
            )
        except Exception as exc:
            logger.warning(
                "Fresh-identity probe: unhandled failure (source=%s): %s",
                state.config.key, exc,
            )
        finally:
            if browser is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(browser.close(), timeout=10.0)

    # ------------------------------------------------------------------
    # _run_coro
    # ------------------------------------------------------------------

    def _run_coro(self, coro):
        if self._loop is None or self._loop.is_closed():
            raise RuntimeError("BrowserSessionManager is not running")
        thread = self._thread
        if thread is not None and not thread.is_alive():
            raise RuntimeError("BrowserSessionManager worker thread is not running")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=BROWSER_FUTURE_TIMEOUT_SECONDS)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TimeoutError(
                f"Browser loop did not complete the coroutine within "
                f"{BROWSER_FUTURE_TIMEOUT_SECONDS:.0f}s; the loop may be stuck"
            ) from None


# ---------------------------------------------------------------------------
# Convenience builder
# ---------------------------------------------------------------------------

def build_default_session_manager(
    sources: Sequence[SourceProfile],
    *,
    user_data_dir: str = "./.browser_profile",
    headless: bool = False,
) -> BrowserSessionManager:
    """Construct a manager from a list of SourceProfile instances.

    An implementation calls this once at startup, passing the profiles
    for every source it talks to. The manager then handles them all
    through one shared browser identity.
    """
    return BrowserSessionManager(
        sources,
        user_data_dir=user_data_dir,
        headless=headless,
    )