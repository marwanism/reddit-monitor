"""Low-overhead source/browser diagnostics.

Writes append-only JSON Lines events under ``logs/source_diagnostics``
so failures can be aggregated later without touching the application
database. The logger is intentionally independent of the normal
application logger: it remains useful when a source or Playwright itself
is the thing that is failing.

Unlike the version this was ported from, this module does not know any
specific source. Callers always pass a source key explicitly, and any
URL-to-source mapping is the caller's responsibility. Reason
classification stays generic.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Optional

DEFAULT_LOG_ROOT = Path("./logs/source_diagnostics")

FATAL_BROWSER_REASON_PATTERNS = (
    ("driver_connection_closed", re.compile(r"connection closed while reading from the driver", re.I)),
    ("browser_context_closed", re.compile(r"target page, context or browser has been closed|browsercontext\.(?:new_page|pages)|context has been closed|browser context.*(?:unavailable|missing)", re.I)),
    ("driver_pipe_closed", re.compile(r"pipe closed by peer|os\.write\(pipe", re.I)),
)

REASON_PATTERNS = (
    *FATAL_BROWSER_REASON_PATTERNS,
    ("page_crashed", re.compile(r"page\.(?:goto|reload|wait_for_timeout|evaluate).*page crashed|target crashed", re.I)),
    ("timeout", re.compile(r"timeout|timed out", re.I)),
    ("captcha_or_challenge", re.compile(r"captcha|challenge|are-you-human|press & hold|verify you are human|blocked", re.I)),
    ("http_429", re.compile(r"(?:http\s*)?429\b|too many requests", re.I)),
    ("http_403", re.compile(r"(?:http\s*)?403\b|forbidden", re.I)),
    ("http_435", re.compile(r"(?:http\s*)?435\b", re.I)),
    ("http_5xx", re.compile(r"(?:http\s*)?5\d\d\b|internal server error|bad gateway|service unavailable", re.I)),
    ("http_4xx", re.compile(r"(?:http\s*)?4\d\d\b|bad request|unauthorized|not found", re.I)),
    ("navigation_error", re.compile(r"page\.(?:goto|reload)|navigation", re.I)),
    ("evaluate_error", re.compile(r"page\.evaluate|evaluation", re.I)),
    ("request_error", re.compile(r"request|fetch|connection|socket|network", re.I)),
)


def classify_reason(message: str, *, status: Optional[int] = None) -> str:
    if status is not None:
        if status == 429:
            return "http_429"
        if status == 403:
            return "http_403"
        if status == 435:
            return "http_435"
        if 500 <= status <= 599:
            return "http_5xx"
        if 400 <= status <= 499:
            return "http_4xx"
    for reason, pattern in REASON_PATTERNS:
        if pattern.search(message):
            return reason
    return "unknown"


def is_fatal_browser_reason(reason: str) -> bool:
    return reason in {name for name, _ in FATAL_BROWSER_REASON_PATTERNS}


def _rss_for_pid(pid: int) -> Optional[int]:
    try:
        raw = Path(f"/proc/{pid}/statm").read_text().split()[1]
        pages = int(raw)
        page_size = os.sysconf("SC_PAGE_SIZE")
        return pages * page_size
    except Exception:
        return None


def _container_memory() -> dict[str, Any]:
    """Container (cgroup v2/v1) memory usage and limit, when readable."""
    out: dict[str, Any] = {}
    candidates = (
        ("container_memory_current_bytes",
         ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes")),
        ("container_memory_limit_bytes",
         ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")),
    )
    for key, paths in candidates:
        for path in paths:
            try:
                raw = Path(path).read_text().strip()
            except Exception:
                continue
            out[key] = None if raw == "max" else int(raw)
            break
    return out


def process_memory_snapshot() -> dict[str, Any]:
    """Lightweight Linux process/RSS snapshot, captured only on
    diagnostic events, not every poll."""
    if not Path("/proc").exists():
        return {}

    current_pid = os.getpid()
    current_rss = _rss_for_pid(current_pid)
    total_descendant_rss = 0
    process_count = 0

    try:
        parent_map: dict[int, int] = {}
        rss_map: dict[int, int] = {}
        for child in Path("/proc").iterdir():
            if not child.name.isdigit():
                continue
            pid = int(child.name)
            rss = _rss_for_pid(pid)
            if rss is None:
                continue
            try:
                stat = (child / "stat").read_text()
                parts = stat.split()
                parent_map[pid] = int(parts[3])
                rss_map[pid] = rss
            except Exception:
                continue

        descendants = {current_pid}
        changed = True
        while changed:
            changed = False
            for pid, parent_pid in parent_map.items():
                if parent_pid in descendants and pid not in descendants:
                    descendants.add(pid)
                    changed = True

        total_descendant_rss = sum(rss_map.get(pid, 0) for pid in descendants)
        process_count = len(descendants & rss_map.keys())
    except Exception:
        pass

    return {
        "pid": current_pid,
        "process_rss_bytes": current_rss,
        "direct_process_tree_rss_bytes": total_descendant_rss,
        "proc_entries_counted": process_count,
        **_container_memory(),
    }


class RetailerDiagnostics:
    """Append low-volume structured diagnostics to source-specific files.

    Kept under the name `RetailerDiagnostics` for the file format to
    remain compatible with any existing readers; the `source_key`
    parameter is what identifies the file.
    """

    def __init__(self, log_root: str | os.PathLike[str] | None = None):
        self.log_root = Path(log_root or os.getenv("SOURCE_DIAGNOSTICS_DIR", DEFAULT_LOG_ROOT))
        self.log_root.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        *,
        source_key: str,
        event: str,
        message: str = "",
        url: Optional[str] = None,
        status: Optional[int] = None,
        operation: Optional[str] = None,
        fatal_browser: Optional[bool] = None,
        extra: Optional[dict[str, Any]] = None,
        include_memory: bool = False,
    ) -> None:
        key = source_key or "unknown"
        reason = classify_reason(message, status=status)
        if fatal_browser is None:
            fatal_browser = is_fatal_browser_reason(reason)

        payload: dict[str, Any] = {
            "timestamp": int(time.time()),
            "timestamp_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "pid": os.getpid(),
            "source_key": key,
            "event": event,
            "operation": operation,
            "reason": reason,
            "fatal_browser": bool(fatal_browser),
            "status": status,
            "url": url,
            "message": message[:2000],
        }
        if extra:
            payload["extra"] = extra
        if include_memory:
            payload["memory"] = process_memory_snapshot()

        source_dir = self.log_root / key
        source_dir.mkdir(parents=True, exist_ok=True)
        date_part = time.strftime("%Y%m%d", time.gmtime())
        path = source_dir / f"events-{os.getpid()}-{date_part}.jsonl"
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception:
            # Diagnostics must never take the browser down.
            return


def iter_events(log_root: str | os.PathLike[str] | None = None) -> Iterable[dict[str, Any]]:
    root = Path(log_root or os.getenv("SOURCE_DIAGNOSTICS_DIR", DEFAULT_LOG_ROOT))
    if not root.exists():
        return
    for path in sorted(root.glob("*/events-*.jsonl")):
        try:
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            continue


def _is_failure_event(event_name: str) -> bool:
    return (
        event_name.endswith("_failure")
        or event_name.endswith("_exception")
        or event_name in {"page_closed_detected", "fetch_unavailable"}
    )


def build_report(
    log_root: str | os.PathLike[str] | None = None,
    *,
    since_epoch: Optional[int] = None,
    source_key: Optional[str] = None,
) -> dict[str, Any]:
    by_source: dict[str, Counter[str]] = defaultdict(Counter)
    event_counts: dict[str, Counter[str]] = defaultdict(Counter)
    fatal_counts: Counter[str] = Counter()
    recovery_counts: Counter[str] = Counter()
    warmup_successes: Counter[str] = Counter()
    first_seen: dict[str, int] = {}
    last_seen: dict[str, int] = {}
    total_failures = 0

    for item in iter_events(log_root):
        if since_epoch is not None and int(item.get("timestamp", 0)) < since_epoch:
            continue
        current = item.get("source_key") or "unknown"
        if source_key and current != source_key:
            continue
        event = item.get("event") or "unknown"
        timestamp = int(item.get("timestamp", 0))
        if current not in first_seen or timestamp < first_seen[current]:
            first_seen[current] = timestamp
        if timestamp > last_seen.get(current, 0):
            last_seen[current] = timestamp
        if event == "warmup_success":
            warmup_successes[current] += 1
        if event.startswith("browser_recovery_"):
            recovery_counts[current] += int(event.endswith("failure"))
        if not _is_failure_event(event):
            continue

        total_failures += 1
        reason = item.get("reason") or "unknown"
        by_source[current][reason] += 1
        event_counts[current][event] += 1
        if item.get("fatal_browser"):
            fatal_counts[current] += 1

    sources = {}
    all_sources = set(by_source) | set(fatal_counts) | set(warmup_successes)
    for key in sorted(all_sources, key=lambda k: (-sum(by_source[k].values()), k)):
        failure_total = sum(by_source[key].values())
        sources[key] = {
            "failure_events": failure_total,
            "fatal_browser_events": fatal_counts[key],
            "warmup_successes": warmup_successes[key],
            "recovery_failures": recovery_counts[key],
            "first_seen": first_seen.get(key),
            "last_seen": last_seen.get(key),
            "reasons": dict(by_source[key].most_common()),
            "events": dict(event_counts[key].most_common()),
        }

    return {
        "generated_at": int(time.time()),
        "total_failure_events": total_failures,
        "sources": sources,
    }