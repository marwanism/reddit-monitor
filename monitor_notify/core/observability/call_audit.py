"""Append-only audit log for application-level source HTTP calls.

Records every source call made by the application in daily JSONL files
so network behavior can be reviewed later without making the database
grow once per poll.

Request bodies are never written. Request payloads are represented by
size/hash metadata only, and sensitive URL/query values are redacted.
For failed (non-2xx / WAF-blocked) responses a short, bounded response
preview may be recorded so the source's actual rejection payload can be
inspected offline.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_CALL_LOG_ROOT = Path("./logs/source_calls")

# Hard cap on how many characters of a failed response body may be written.
MAX_RESPONSE_PREVIEW_CHARS = 512

_SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "access_token",
    "authorization",
    "bearer",
    "cookie",
    "password",
    "secret",
    "token",
    "client_secret",
    "signature",
}

_SAFE_HEADER_NAMES = {
    "accept",
    "content-type",
    "x-client-id",
    "x-requested-for-operation-name",
    "x-page-request-id",
    "user-agent",
}


def _is_sensitive_key(key: str) -> bool:
    key = key.strip().lower().replace("-", "_")
    return key in _SENSITIVE_KEYS or any(
        fragment in key for fragment in ("token", "secret", "password", "authorization")
    )


def sanitize_url(url: str, params: Optional[Mapping[str, Any]] = None) -> str:
    """Return a reviewable URL with sensitive query values redacted."""
    parts = urlsplit(url)
    query_pairs = list(parse_qsl(parts.query, keep_blank_values=True))

    if params:
        for key, value in params.items():
            if isinstance(value, (list, tuple)):
                for item in value:
                    query_pairs.append((str(key), str(item)))
            else:
                query_pairs.append((str(key), str(value)))

    sanitized_pairs = [
        (key, "<redacted>" if _is_sensitive_key(key) else value)
        for key, value in query_pairs
    ]
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            parts.path,
            urlencode(sanitized_pairs, doseq=True),
            parts.fragment,
        )
    )


def _safe_headers(headers: Optional[Mapping[str, Any]]) -> dict[str, str]:
    if not headers:
        return {}
    output: dict[str, str] = {}
    for key, value in headers.items():
        name = str(key).lower()
        if name not in _SAFE_HEADER_NAMES:
            continue
        output[name] = "<redacted>" if _is_sensitive_key(name) else str(value)
    return output


def _body_metadata(data: Any) -> tuple[Optional[int], Optional[str]]:
    if data is None:
        return None, None
    if isinstance(data, bytes):
        raw = data
    elif isinstance(data, str):
        raw = data.encode("utf-8", "replace")
    else:
        try:
            raw = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        except Exception:
            raw = repr(data).encode("utf-8", "replace")
    return len(raw), hashlib.sha256(raw).hexdigest()


def _clip_response_preview(preview: Optional[str]) -> Optional[str]:
    if not preview:
        return None
    try:
        clipped = preview[:MAX_RESPONSE_PREVIEW_CHARS]
    except Exception:
        return None
    return clipped.replace("\r", " ").replace("\n", " ")


class SourceCallAudit:
    """Low-overhead, append-only JSONL audit log for source calls."""

    def __init__(
        self,
        log_root: str | os.PathLike[str] | None = None,
        *,
        enabled: bool = True,
    ) -> None:
        self.enabled = enabled
        self.log_root = Path(log_root or os.getenv("SOURCE_CALL_LOG_DIR", DEFAULT_CALL_LOG_ROOT))
        if self.enabled:
            self.log_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record(
        self,
        *,
        source_key: Optional[str],
        operation: str,
        method: str,
        url: str,
        started_monotonic: float,
        status: Optional[int] = None,
        ok: Optional[bool] = None,
        response_url: Optional[str] = None,
        request_params: Optional[Mapping[str, Any]] = None,
        request_headers: Optional[Mapping[str, Any]] = None,
        request_body: Any = None,
        response_bytes: Optional[int] = None,
        response_preview: Optional[str] = None,
        browser_generation: Optional[int] = None,
        attempt: Optional[int] = None,
        error: Optional[BaseException | str] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        if not self.enabled:
            return

        request_bytes, request_sha256 = _body_metadata(request_body)
        elapsed_ms = round((time.monotonic() - started_monotonic) * 1000, 2)
        safe_error = None if error is None else str(error)[:2000]

        payload: dict[str, Any] = {
            "timestamp": int(time.time()),
            "timestamp_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "call_id": str(uuid.uuid4()),
            "process_pid": os.getpid(),
            "source_key": source_key or "unknown",
            "operation": operation,
            "method": method.upper(),
            "url": sanitize_url(url, request_params),
            "response_url": sanitize_url(response_url) if response_url else None,
            "status": status,
            "ok": ok,
            "latency_ms": elapsed_ms,
            "request_bytes": request_bytes,
            "request_sha256": request_sha256,
            "response_bytes": response_bytes,
            "response_preview": _clip_response_preview(response_preview),
            "browser_generation": browser_generation,
            "attempt": attempt,
            "error": safe_error,
            "request_headers": _safe_headers(request_headers),
        }
        if extra:
            payload["extra"] = extra

        source_dir = self.log_root / (source_key or "unknown")
        try:
            source_dir.mkdir(parents=True, exist_ok=True)
            date_part = time.strftime("%Y%m%d", time.gmtime())
            path = source_dir / f"calls-{date_part}.jsonl"
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._lock:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
        except Exception:
            return


# Backwards-compatible alias for code that predates the generalisation.
RetailerCallAudit = SourceCallAudit