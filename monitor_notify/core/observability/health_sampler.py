"""In-process health sampler.

A background thread reads the session manager's health snapshot on a
fixed interval and stores samples in a bounded ring buffer. The /report
command uses the buffer to produce a duty-cycle report of the current
run.

The `HealthSample.state` property distinguishes four conditions:

    healthy         browser loop alive, no source currently blocked
    source-blocked  browser loop alive, at least one source is blocked
    loop-stalled    refresh-loop heartbeat has not advanced
    unreachable     sampler error

The distinction between healthy and source-blocked is important: a
source-level block is not a container failure. The container continues
to serve every other source and its health endpoint reports 200. Only
the coverage metric in the aggregate report cares about source blocks.
"""
from __future__ import annotations

import collections
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 5.0
DEFAULT_CAPACITY = 20000  # ~27 hours at 5s cadence
LOOP_STALL_THRESHOLD_SECONDS = 90.0


@dataclass
class HealthSample:
    ts: float
    generation: Optional[int] = None
    blocked_sources: List[str] = field(default_factory=list)
    warm_sources: List[str] = field(default_factory=list)
    cold_sources: List[str] = field(default_factory=list)
    probe_in_flight_sources: List[str] = field(default_factory=list)
    heartbeat_age: Optional[float] = None
    recovering: bool = False
    error: Optional[str] = None

    @property
    def state(self) -> str:
        if self.error is not None:
            return "unreachable"
        if (
            self.heartbeat_age is not None
            and self.heartbeat_age > LOOP_STALL_THRESHOLD_SECONDS
        ):
            return "loop-stalled"
        if self.blocked_sources:
            return "source-blocked"
        return "healthy"

    @classmethod
    def from_snapshot(cls, ts: float, snapshot: Dict[str, Any]) -> "HealthSample":
        waf = snapshot.get("waf_probe_state") or {}
        probe_in_flight: List[str] = []
        if isinstance(waf, dict):
            for source_key, state in waf.items():
                if isinstance(state, dict) and state.get("probe_in_flight"):
                    probe_in_flight.append(source_key)

        return cls(
            ts=ts,
            generation=snapshot.get("browser_generation"),
            blocked_sources=list(snapshot.get("captcha_blocked_sources") or []),
            warm_sources=list(snapshot.get("warm_sources") or []),
            cold_sources=list(snapshot.get("cold_sources") or []),
            probe_in_flight_sources=probe_in_flight,
            heartbeat_age=snapshot.get("refresh_loop_seconds_since_heartbeat"),
            recovering=bool(snapshot.get("recovering", False)),
        )

    @classmethod
    def from_http_payload(
        cls,
        ts: float,
        status: Optional[int],
        payload: Optional[Dict[str, Any]],
        error: Optional[str],
    ) -> "HealthSample":
        if payload is None:
            return cls(
                ts=ts,
                error=error or (f"HTTP {status}" if status else "no response"),
            )
        browser = payload.get("browser") or {}
        return cls.from_snapshot(ts, browser)

    # -- JSONL serialisation ------------------------------------------------

    def to_json_line(self) -> str:
        return json.dumps({
            "ts": round(self.ts, 3),
            "g": self.generation,
            "b": self.blocked_sources,
            "w": self.warm_sources,
            "c": self.cold_sources,
            "f": self.probe_in_flight_sources,
            "h": self.heartbeat_age,
            "r": self.recovering,
            "e": self.error,
        }, separators=(",", ":"))

    @classmethod
    def from_json_line(cls, line: str) -> "HealthSample":
        obj = json.loads(line)
        return cls(
            ts=float(obj["ts"]),
            generation=obj.get("g"),
            blocked_sources=list(obj.get("b") or []),
            warm_sources=list(obj.get("w") or []),
            cold_sources=list(obj.get("c") or []),
            probe_in_flight_sources=list(obj.get("f") or []),
            heartbeat_age=obj.get("h"),
            recovering=bool(obj.get("r", False)),
            error=obj.get("e"),
        )


class HealthSampler:
    """Background thread sampling the session manager's health snapshot."""

    def __init__(
        self,
        session_manager,
        *,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        capacity: int = DEFAULT_CAPACITY,
        log_dir: Optional[Path] = None,
    ) -> None:
        self._manager = session_manager
        self._interval = interval_seconds
        self._samples: "collections.deque[HealthSample]" = collections.deque(maxlen=capacity)
        self._samples_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._log_dir = Path(log_dir) if log_dir else None
        self._current_log_path: Optional[Path] = None

    @property
    def interval_seconds(self) -> float:
        return self._interval

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="health-sampler",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5)

    def samples(self) -> List[HealthSample]:
        with self._samples_lock:
            return list(self._samples)

    def _run(self) -> None:
        next_sample_at = time.monotonic()
        while not self._stop.is_set():
            now = time.monotonic()
            if now < next_sample_at:
                self._stop.wait(min(next_sample_at - now, 1.0))
                continue
            try:
                snapshot = self._manager.browser_health_snapshot()
                sample = HealthSample.from_snapshot(time.time(), snapshot)
            except Exception as exc:
                sample = HealthSample(ts=time.time(), error=str(exc))

            with self._samples_lock:
                self._samples.append(sample)
            self._maybe_write_sample(sample)

            next_sample_at += self._interval
            if time.monotonic() - next_sample_at > self._interval:
                next_sample_at = time.monotonic() + self._interval

    def _maybe_write_sample(self, sample: HealthSample) -> None:
        if self._log_dir is None:
            return
        try:
            today = time.strftime("%Y%m%d", time.gmtime(sample.ts))
            path = self._log_dir / f"{today}.jsonl"
            if path != self._current_log_path:
                self._log_dir.mkdir(parents=True, exist_ok=True)
                self._current_log_path = path
            with path.open("a", encoding="utf-8") as fh:
                fh.write(sample.to_json_line() + "\n")
        except Exception as exc:
            logger.debug("Could not write health sample to disk: %s", exc)


_singleton: Optional[HealthSampler] = None
_singleton_lock = threading.Lock()


def start_sampler(
    session_manager,
    *,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    log_dir: Optional[Path] = None,
) -> HealthSampler:
    """Start the process-wide health sampler (idempotent)."""
    global _singleton
    with _singleton_lock:
        if _singleton is not None:
            return _singleton
        sampler = HealthSampler(
            session_manager,
            interval_seconds=interval_seconds,
            log_dir=log_dir,
        )
        sampler.start()
        _singleton = sampler
        return sampler


def stop_sampler() -> None:
    global _singleton
    with _singleton_lock:
        sampler = _singleton
        _singleton = None
    if sampler is not None:
        sampler.stop()


def get_sampler() -> Optional[HealthSampler]:
    with _singleton_lock:
        return _singleton