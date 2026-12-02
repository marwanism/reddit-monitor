"""Requests-compatible facade over the shared BrowserSessionManager.

Adapters used to build their own `requests.Session()` objects, each with
its own User-Agent, TLS handshake, and empty cookie jar. This module
lets them keep the `session.get(...)` / `session.post(...)` shape while
every byte actually goes out through the shared browser identity.

Not a full requests shim — only the surface adapters actually use.
"""
from __future__ import annotations

import json as json_module
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    from .session_manager import BrowserSessionManager, RawHttpResult


class CompatResponse:
    """Minimal requests.Response-compatible facade over a RawHttpResult."""

    def __init__(self, raw: "RawHttpResult"):
        self._raw = raw
        self.status_code = raw.status
        self.headers: Dict[str, str] = dict(raw.headers)
        self.ok = raw.ok
        self.url = raw.url

    @property
    def content(self) -> bytes:
        return self._raw.body

    @property
    def text(self) -> str:
        return self._raw.body.decode("utf-8", errors="replace")

    @property
    def encoding(self) -> Optional[str]:
        # .content.decode(response.encoding or "utf-8") call sites fall
        # back to utf-8, which matches every response body we have seen.
        return None

    def json(self) -> Any:
        return json_module.loads(self._raw.body.decode("utf-8", errors="replace"))

    def raise_for_status(self) -> None:
        if not self._raw.ok:
            raise RuntimeError(f"HTTP {self._raw.status} for {self._raw.url}")


class CompatSession:
    """Drop-in-shaped replacement for requests.Session.

    Each adapter gets its own CompatSession instance (so `.headers` can
    hold adapter-specific default headers, and the
    swap-then-restore pattern some adapters use still works), but every
    instance is bound to the same underlying session_manager, so they
    all share one TLS/HTTP2 fingerprint and cookie jar.
    """

    def __init__(
        self,
        session_manager: "BrowserSessionManager",
        default_headers: Optional[Dict[str, str]] = None,
    ):
        self._session_manager = session_manager
        self.headers: Dict[str, str] = dict(default_headers or {})

    def _merge_headers(self, headers: Optional[Dict[str, str]]) -> Dict[str, str]:
        merged = dict(self.headers)
        if headers:
            merged.update(headers)
        return merged

    def get(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
        allow_redirects: bool = True,
        **_ignored: Any,
    ) -> CompatResponse:
        raw = self._session_manager.request_get(
            url,
            params=_stringify_params(params),
            headers=self._merge_headers(headers),
            timeout_ms=(timeout * 1000) if timeout else None,
            max_redirects=20 if allow_redirects else 0,
        )
        return CompatResponse(raw)

    def post(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        json: Optional[Any] = None,
        data: Optional[Any] = None,
        timeout: Optional[float] = None,
        **_ignored: Any,
    ) -> CompatResponse:
        merged_headers = self._merge_headers(headers)
        body = data
        if json is not None:
            body = json_module.dumps(json)
            merged_headers.setdefault("content-type", "application/json")
        raw = self._session_manager.request_post(
            url,
            params=_stringify_params(params),
            headers=merged_headers,
            data=body,
            timeout_ms=(timeout * 1000) if timeout else None,
        )
        return CompatResponse(raw)


def _stringify_params(params: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    """Playwright's request context wants string query param values."""
    if not params:
        return None
    return {key: str(value) for key, value in params.items() if value is not None}