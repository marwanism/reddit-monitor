"""Shared browser identity layer.

One `BrowserSessionManager` per container. It owns a single persistent
Playwright context and provides synchronous, thread-safe access to it
via three entry points:

  - `request_get` / `request_post`: raw HTTP through the context's API
    request client.
  - `fetch_from_page`: run `fetch()` inside a temporary real page, for
    sources that require page-origin semantics or browser-issued
    cookies.
  - `get_cookie_value`: read a cookie, bootstrapping a session if the
    cookie is missing.

Per-source behaviour (which URLs are probes, which statuses are blocks,
how aggressive the recovery should be) is declared in a `SourceProfile`
and passed to the manager at construction. The framework never
hardcodes a specific source.

The manager is the single most important piece of infrastructure in the
skeleton. It is a direct port of the one built and debugged in
pokemon_bot, with the Target-specific tuning moved into
`SourceProfile`.
"""

from .diagnostics import RetailerDiagnostics as SourceDiagnostics
from .diagnostics import (
    build_report,
    classify_reason,
    is_fatal_browser_reason,
    process_memory_snapshot,
)
from .http_compat import CompatResponse, CompatSession
from .session_manager import (
    BrowserSessionManager,
    RawHttpResult,
    SourceProfile,
    StaleBrowserGeneration,
    WafCooldownActive,
    build_default_session_manager,
)

__all__ = [
    "BrowserSessionManager",
    "CompatResponse",
    "CompatSession",
    "RawHttpResult",
    "SourceDiagnostics",
    "SourceProfile",
    "StaleBrowserGeneration",
    "WafCooldownActive",
    "build_default_session_manager",
    "build_report",
    "classify_reason",
    "is_fatal_browser_reason",
    "process_memory_snapshot",
]