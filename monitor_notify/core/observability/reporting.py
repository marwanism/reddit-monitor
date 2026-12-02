"""Report builders for the /report Discord command.

Three entry points:

  build_log_report()          -- the in-process log ring buffer analysed
                                 with log_analysis.
  build_health_report()       -- the local container's health samples.
  build_fleet_health_report() -- the local container's samples plus
                                 every configured peer, merged and
                                 summarised at the fleet level.

Every function is synchronous. The Discord command wraps them in
asyncio.to_thread because log_analysis on a 20k-line buffer takes a few
hundred milliseconds and reporting on the browser loop would stall the
Discord event loop.
"""
from __future__ import annotations

import logging
import re
from typing import List

from ..config import MONITOR_PEER_URLS
from .health_aggregator import (
    build_fleet_aggregate_section,
    fetch_all_peers,
    local_samples,
)
from .health_sampler import HealthSample
from .log_analysis import (
    DEFAULT_IGNORE,
    analyse,
    format_log_report,
)
from .health_sampler import get_sampler
from ..log_buffer import get_buffer

logger = logging.getLogger(__name__)

DEFAULT_LOG_TOP = 15
DEFAULT_RECENT_EVENTS = 20


# ---------------------------------------------------------------------------
# Log report
# ---------------------------------------------------------------------------

def build_log_report(
    *,
    top: int = DEFAULT_LOG_TOP,
    window: float = 1.0,
) -> str:
    """Return a text log summary built from the in-process ring buffer."""
    buffer = get_buffer()
    if buffer is None or len(buffer) == 0:
        return "No log lines have been captured yet."

    lines = buffer.lines()
    ignore = [re.compile(p) for p in DEFAULT_IGNORE]
    report = analyse(lines, ignore, window=window, loose=False)
    body = format_log_report(report, top=top)
    header = (
        f"LOG SUMMARY (from in-process ring buffer, "
        f"{len(lines)} lines captured)\n"
        f"{'=' * 60}\n"
    )
    return header + body


# ---------------------------------------------------------------------------
# Health report (single container)
# ---------------------------------------------------------------------------

def build_health_report() -> str:
    """Return a text health report built from the in-process sampler."""
    sampler = get_sampler()
    if sampler is None:
        return "Health sampler is not running."

    from .health_aggregator import ContainerSamples
    # Reuse the aggregator's per-container summary by constructing a
    # ContainerSamples for the local container and passing an empty peer
    # list. This keeps the per-container section format identical between
    # the standalone report and the fleet report.
    local = local_samples()
    return _format_per_container(local, recent_events=DEFAULT_RECENT_EVENTS)


def _format_per_container(
    container,
    *,
    recent_events: int = DEFAULT_RECENT_EVENTS,
) -> str:
    """Render a ContainerSamples as the standard duty-cycle section."""
    if not container.reachable:
        return f"CONTAINER: {container.container_id}\n  unreachable: {container.error}"
    if not container.samples:
        return f"CONTAINER: {container.container_id}\n  no samples captured"
    return build_duty_cycle_section(
        container.samples,
        interval=container.interval_seconds or 5.0,
        recent_events=recent_events,
    )


def build_duty_cycle_section(
    samples: List[HealthSample],
    *,
    interval: float,
    recent_events: int = DEFAULT_RECENT_EVENTS,
) -> str:
    """Render one container's samples as a duty-cycle text section.

    This is a rewritten version of the aggregator's per-container
    output; the aggregator produces the fleet-level summary and this
    function produces the individual one. Both use the same state
    vocabulary so the numbers line up.
    """
    if not samples:
        return "No health samples have been captured yet."

    start = samples[0].ts
    end = samples[-1].ts
    span = max(0.0, end - start)
    total = len(samples) or 1
    states = ("healthy", "source-blocked", "loop-stalled", "unreachable")

    out: List[str] = []
    out.append("HEALTH DUTY-CYCLE REPORT")
    out.append(f"  Sampled:  {_iso_utc(start)} -> {_iso_utc(end)}  ({_fmt_duration(span)})")
    out.append(f"  Interval: {interval:g}s")
    out.append(f"  Samples:  {len(samples)}")

    # UPTIME
    out.append("")
    out.append("UPTIME")
    counts: dict[str, int] = {s: 0 for s in states}
    for s in samples:
        counts[s.state] = counts.get(s.state, 0) + 1
    for state in states:
        n = counts.get(state, 0)
        pct = 100.0 * n / total
        out.append(
            f"  {state:<14}  {n:>6} samples ({pct:5.2f}%)  "
            f"~{_fmt_duration(n * interval)}"
        )

    # WINDOWS
    windows = _build_windows(samples)
    complete = [w for w in windows if not w.truncated]
    out.append("")
    out.append("WINDOWS")
    out.append(
        f"  {len(complete)} complete window(s); "
        f"{len(windows) - len(complete)} truncated at the observation boundary"
    )

    for state in ("healthy", "source-blocked", "loop-stalled"):
        durations = [w.naive_duration for w in complete if w.state == state]
        if not durations:
            continue
        adjusted = [d + interval for d in durations]
        out.append(f"  {state} windows:")
        out.append(f"    count:   {len(adjusted)}")
        out.append(f"    mean:    {_fmt_duration(statistics_mean(adjusted))}")
        out.append(f"    median:  {_fmt_duration(statistics_median(adjusted))}")
        out.append(f"    min:     {_fmt_duration(min(adjusted))}")
        out.append(f"    max:     {_fmt_duration(max(adjusted))}")
        out.append(f"    p90:     {_fmt_duration(_percentile(adjusted, 90))}")
        out.append(f"    p99:     {_fmt_duration(_percentile(adjusted, 99))}")

    # DUTY CYCLE
    healthy_durations = [w.naive_duration + interval for w in complete if w.state == "healthy"]
    blocked_durations = [w.naive_duration + interval for w in complete if w.state == "source-blocked"]
    if healthy_durations and blocked_durations:
        mean_h = statistics_mean(healthy_durations)
        mean_s = statistics_mean(blocked_durations)
        total_mean = mean_h + mean_s
        out.append("")
        out.append("DUTY CYCLE")
        out.append(f"  mean healthy window:        {_fmt_duration(mean_h)}")
        out.append(f"  mean source-blocked window: {_fmt_duration(mean_s)}")
        out.append(f"  fraction healthy:           {100 * mean_h / total_mean:5.2f}%")

    # RECENT EVENTS
    out.append("")
    out.append(f"RECENT EVENTS (last {recent_events})")
    recent = [w for w in windows if not w.truncated][-recent_events:]
    if not recent:
        out.append("  no complete windows to list")
    else:
        for w in recent:
            duration = w.naive_duration + interval
            out.append(
                f"  {_iso_utc(w.start)}  {w.state:<14} "
                f"{_fmt_duration(duration):>8}  ({w.sample_count} samples)"
            )

    return "\n".join(out)


# ---------------------------------------------------------------------------
# Fleet health report
# ---------------------------------------------------------------------------

def build_fleet_health_report(
    *,
    recent_events: int = DEFAULT_RECENT_EVENTS,
) -> str:
    """Return a health report covering the local container plus every
    configured peer.

    When MONITOR_PEER_URLS is empty, this is the local container's
    report with a one-line note that no peers are configured. When
    peers are set, the aggregate section leads and each container's
    duty-cycle section follows.
    """
    containers = [local_samples()]
    if MONITOR_PEER_URLS:
        containers.extend(fetch_all_peers(list(MONITOR_PEER_URLS)))

    out: List[str] = []
    out.append(build_fleet_aggregate_section(containers))
    out.append("")
    for c in containers:
        out.append("=" * 72)
        out.append(f"CONTAINER: {c.container_id}")
        if c.source_url:
            out.append(f"  source: {c.source_url}")
        out.append("=" * 72)
        out.append(_format_per_container(c, recent_events=recent_events))
        out.append("")

    return "\n".join(out)


# ---------------------------------------------------------------------------
# Small helpers (avoid importing statistics as a name collision elsewhere)
# ---------------------------------------------------------------------------

def statistics_mean(values: List[float]) -> float:
    import statistics
    return statistics.mean(values)


def statistics_median(values: List[float]) -> float:
    import statistics
    return statistics.median(values)


def _percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    k = (len(values) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(values) - 1)
    return values[f] + (values[c] - values[f]) * (k - f)


def _fmt_duration(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.1f}h"
    if seconds >= 120:
        return f"{seconds / 60:.1f}m"
    return f"{seconds:.1f}s"


def _iso_utc(ts: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Window helpers (small local copy of the aggregator's window logic so
# reporting does not depend on health_aggregator internals)
# ---------------------------------------------------------------------------

from dataclasses import dataclass as _dc


@_dc
class _Window:
    state: str
    start: float
    end: float
    sample_count: int
    truncated: bool = False

    @property
    def naive_duration(self) -> float:
        return max(0.0, self.end - self.start)


def _build_windows(samples: List[HealthSample]) -> List[_Window]:
    if not samples:
        return []
    windows: List[_Window] = []
    state = samples[0].state
    start = end = samples[0].ts
    count = 1
    for s in samples[1:]:
        if s.state == state:
            end = s.ts
            count += 1
        else:
            windows.append(_Window(state, start, end, count))
            state = s.state
            start = end = s.ts
            count = 1
    windows.append(_Window(state, start, end, count))
    if windows:
        windows[0].truncated = True
        windows[-1].truncated = True
    return windows