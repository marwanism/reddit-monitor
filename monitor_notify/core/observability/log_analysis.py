"""Generic log analysis for the /report command.

Reads lines from any iterable of log strings (usually the in-process
ring buffer), groups WARNING/ERROR/CRITICAL lines into incidents, and
produces a summary suitable for a Discord message attachment.

This is a generalised port of the analysis script that shipped with the
sibling PokeTracker project. The framework keeps only the parts that
are useful regardless of source: round parsing, incident grouping, and
unique-error aggregation. Source-specific event extraction (WAF
episodes, probe timelines, per-retailer HTTP outcome tables) is
intentionally absent; an implementation that needs those sections
layers them on top of the structures returned by ``analyse``.

Round parsing matches the format produced by
``PollingRoundSummary.as_log_line()``:

    Polling cycle completed in 0.21s: sources_polled=1 watches_attempted=10
    observations=10 notifications_queued=0 skipped_lease=0
    skipped_no_adapter=0 errors=0
"""
from __future__ import annotations

import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Optional

TS_FORMAT = "%Y-%m-%d %H:%M:%S"
ERROR_LEVELS = {"WARNING", "ERROR", "CRITICAL"}

# Lines that match this pattern are considered structured log lines.
# Lines that do not are ignored by the analysis (log setup chatter,
# tracebacks, anything on stderr from a different format).
LINE_RE = re.compile(
    r"(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) "
    r"(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL) "
    r"(?P<logger>\S+) (?P<msg>.*)$"
)

ROUND_RE = re.compile(
    r"Polling cycle completed in (?P<dur>[\d.]+)s: "
    r"sources_polled=(?P<sp>\d+) "
    r"watches_attempted=(?P<att>\d+) "
    r"observations=(?P<obs>\d+) "
    r"notifications_queued=(?P<notif>\d+) "
    r"skipped_lease=(?P<skip_lease>\d+) "
    r"skipped_no_adapter=(?P<skip_no_adapter>\d+) "
    r"errors=(?P<errors>\d+)"
)

# Noise that appears in every deployment and is never worth reporting.
DEFAULT_IGNORE = [
    r"voice will NOT be supported",
]


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
ID_LIST_RE = re.compile(
    r"\[\s*(?:'[^']*'|\"[^\"]*\"|\d+)"
    r"(?:\s*,\s*(?:'[^']*'|\"[^\"]*\"|\d+))*\s*\]"
)
HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
NUMERIC_RE = re.compile(r"\b\d{5,}\b")
DURATION_RE = re.compile(r"\b\d+\.\d+s\b")


def normalise(message: str, *, loose: bool = False) -> str:
    """Collapse variable parts of a message so equal failures group together."""
    text = re.sub(r"""\bbody=(['"]).*$""", "body=…", message)
    text = UUID_RE.sub("<uuid>", text)
    text = ID_LIST_RE.sub("[…]", text)
    text = re.sub(r"\bgeneration=\d+", "generation=N", text, flags=re.I)
    text = HEX_RE.sub("<hex>", text)
    text = NUMERIC_RE.sub("N", text)
    text = DURATION_RE.sub("<t>s", text)
    if loose:
        text = re.sub(r"\d+", "N", text)
    return text if len(text) <= 170 else text[:167] + "…"


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class Round:
    ts: datetime
    duration: float
    sources_polled: int
    watches_attempted: int
    observations: int
    notifications_queued: int
    skipped_lease: int
    skipped_no_adapter: int
    errors: int

    @property
    def kind(self) -> str:
        if self.watches_attempted == 0:
            return "empty"
        if self.errors == 0:
            return "success"
        if self.errors >= self.watches_attempted:
            return "failed"
        return "partial"


@dataclass
class ErrorLine:
    ts: datetime
    level: str
    logger: str
    sig: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.level, self.logger, self.sig)


@dataclass
class UniqueError:
    lines: list[tuple[str, str, str]]
    count: int
    first: datetime
    last: datetime


@dataclass
class LogReport:
    rounds: list[Round]
    error_types: Counter
    error_levels: Counter
    first_ts: Optional[datetime]
    last_ts: Optional[datetime]
    lines_read: int
    lines_parsed: int
    unique_errors: list[UniqueError] = field(default_factory=list)
    incident_count: int = 0
    error_line_count: int = 0
    window: float = 1.0


# ---------------------------------------------------------------------------
# Incident grouping
# ---------------------------------------------------------------------------

def _build_incidents(lines: list[ErrorLine], window: float) -> list[list[ErrorLine]]:
    """Group error lines that were logged within ``window`` seconds.

    A line whose key already appears in the current incident starts a
    new incident even if it is within the window, so a repeating error
    that fires many times per second does not collapse into one incident.
    """
    incidents: list[list[ErrorLine]] = []
    current: list[ErrorLine] = []

    for line in lines:
        if current:
            gap = abs((line.ts - current[-1].ts).total_seconds())
            repeated = any(other.key == line.key for other in current)
            if window < 0 or gap > window or repeated:
                incidents.append(current)
                current = []
        current.append(line)

    if current:
        incidents.append(current)
    return incidents


def _group_unique(incidents: list[list[ErrorLine]]) -> list[UniqueError]:
    groups: dict[tuple, UniqueError] = {}
    for incident in incidents:
        keys = [line.key for line in incident]
        group_key = tuple(sorted(keys))
        first, last = incident[0].ts, incident[-1].ts
        existing = groups.get(group_key)
        if existing is None:
            groups[group_key] = UniqueError(keys, 1, first, last)
        else:
            existing.count += 1
            existing.first = min(existing.first, first)
            existing.last = max(existing.last, last)
    return sorted(groups.values(), key=lambda g: (-g.count, g.first))


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def analyse(
    lines: Iterable[str],
    ignore: Optional[list[re.Pattern[str]]] = None,
    *,
    window: float = 1.0,
    loose: bool = False,
) -> LogReport:
    """Parse log lines and return a summary report."""
    if ignore is None:
        ignore = [re.compile(p) for p in DEFAULT_IGNORE]

    rounds: list[Round] = []
    error_types: Counter = Counter()
    error_levels: Counter = Counter()
    error_lines: list[ErrorLine] = []
    first_ts: Optional[datetime] = None
    last_ts: Optional[datetime] = None
    read = parsed = 0

    for raw in lines:
        read += 1
        match = LINE_RE.search(raw.rstrip("\r\n"))
        if not match:
            continue
        parsed += 1
        ts = datetime.strptime(match["ts"], TS_FORMAT)
        first_ts = first_ts or ts
        last_ts = ts
        level = match["level"]
        message = match["msg"]

        round_match = ROUND_RE.search(message)
        if round_match:
            rounds.append(Round(
                ts=ts,
                duration=float(round_match["dur"]),
                sources_polled=int(round_match["sp"]),
                watches_attempted=int(round_match["att"]),
                observations=int(round_match["obs"]),
                notifications_queued=int(round_match["notif"]),
                skipped_lease=int(round_match["skip_lease"]),
                skipped_no_adapter=int(round_match["skip_no_adapter"]),
                errors=int(round_match["errors"]),
            ))
            continue

        if level not in ERROR_LEVELS:
            continue
        if any(p.search(message) for p in ignore):
            continue

        error_levels[level] += 1
        error_types[(level, _classify(message))] += 1
        error_lines.append(
            ErrorLine(ts, level, match["logger"], normalise(message, loose=loose))
        )

    incidents = _build_incidents(error_lines, window)

    return LogReport(
        rounds=rounds,
        error_types=error_types,
        error_levels=error_levels,
        first_ts=first_ts,
        last_ts=last_ts,
        lines_read=read,
        lines_parsed=parsed,
        unique_errors=_group_unique(incidents),
        incident_count=len(incidents),
        error_line_count=len(error_lines),
        window=window,
    )


# ---------------------------------------------------------------------------
# Classification for the error types table
# ---------------------------------------------------------------------------

CATEGORY_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"Lease (?P<k>\S+): released"), "Lease released ({k})"),
    (re.compile(r"Lease (?P<k>\S+): acquired"), "Lease acquired ({k})"),
    (re.compile(r"WAF probe #\d+ still blocked"), "WAF probe still blocked"),
    (re.compile(r"Starting (?:soft|hard) WAF recovery"), "WAF recovery started"),
    (re.compile(r"Profile reset is cooling down"), "Profile reset cooldown"),
    (re.compile(r"Page crashed for (?P<k>\S+)"), "Page crashed ({k})"),
    (re.compile(r"Retailer challenge detected for (?P<k>\S+)"), "Challenge detected ({k})"),
    (re.compile(r"Challenge detected for (?P<k>\S+)"), "Challenge detected ({k})"),
    (re.compile(r"Browser recovery complete"), "Browser recovery complete"),
    (re.compile(r"Fatal browser error"), "Fatal browser error"),
    (re.compile(r"Rejected by filter"), "Rejected by filter"),
]


def _classify(message: str) -> str:
    for pattern, template in CATEGORY_RULES:
        match = pattern.search(message)
        if match:
            return template.format(**match.groupdict())
    return normalise(message)


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def _fmt_duration(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.1f}h"
    if seconds >= 120:
        return f"{seconds / 60:.1f}m"
    return f"{seconds:.1f}s"


def _longest_streak(rounds: list[Round], want_success: bool) -> tuple[int, Optional[float]]:
    best = cur = 0
    start = prev = None
    best_start = best_end = None
    for r in rounds:
        if r.kind == "empty":
            continue
        if (r.kind == "success") == want_success:
            if cur == 0:
                start = r.ts
            cur += 1
            prev = r.ts
            if cur > best:
                best, best_start, best_end = cur, start, prev
        else:
            cur = 0
    if best and best_start and best_end:
        return best, (best_end - best_start).total_seconds()
    return best, None


def _clip(text: str, width: int = 200) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def format_log_report(report: LogReport, *, top: int = 15) -> str:
    """Render a LogReport as plain text."""
    out: list[str] = []

    rounds = [r for r in report.rounds if r.kind != "empty"]
    success = [r for r in rounds if r.kind == "success"]
    partial = [r for r in rounds if r.kind == "partial"]
    failed = [r for r in rounds if r.kind == "failed"]

    out.append("LOG WINDOW")
    if report.first_ts and report.last_ts:
        span = (report.last_ts - report.first_ts).total_seconds()
        out.append(
            f"  {report.first_ts:%Y-%m-%d %H:%M:%S} -> "
            f"{report.last_ts:%Y-%m-%d %H:%M:%S}  ({_fmt_duration(span)})"
        )
    out.append(f"  lines read: {report.lines_read}, parsed: {report.lines_parsed}")

    out.append("")
    out.append("POLLING ROUNDS")
    if not rounds:
        out.append("  no polling round lines found")
    else:
        pct = lambda n: f"{100 * n / len(rounds):.1f}%"
        out.append(f"  total:       {len(rounds)}")
        out.append(f"  successful:  {len(success)} ({pct(len(success))})")
        out.append(f"  partial:     {len(partial)} ({pct(len(partial))})")
        out.append(f"  failed:      {len(failed)} ({pct(len(failed))})")
        out.append(
            f"  avg round duration: "
            f"{statistics.mean(r.duration for r in rounds):.2f}s"
        )

        out.append("")
        out.append("TIME BETWEEN SUCCESSFUL ROUNDS")
        gaps = [
            (b.ts - a.ts).total_seconds()
            for a, b in zip(success, success[1:])
        ]
        if gaps:
            out.append(
                f"  average: {statistics.mean(gaps):.1f}s   "
                f"median: {statistics.median(gaps):.1f}s   "
                f"min: {min(gaps):.0f}s   max: {_fmt_duration(max(gaps))}   "
                f"({len(gaps)} gaps)"
            )
        else:
            out.append("  n/a (need at least two successful rounds)")

        ok_n, ok_span = _longest_streak(rounds, True)
        bad_n, bad_span = _longest_streak(rounds, False)
        out.append("")
        out.append("STREAKS")
        out.append(
            f"  longest success streak: {ok_n} rounds"
            + (f" (~{_fmt_duration(ok_span)})" if ok_span else "")
        )
        out.append(
            f"  longest failure streak: {bad_n} rounds"
            + (f" (~{_fmt_duration(bad_span)})" if bad_span else "")
        )

    total_errors = sum(report.error_levels.values())
    out.append("")
    out.append("ERRORS (WARNING/ERROR/CRITICAL lines)")
    out.append(
        f"  total: {total_errors}  "
        + "  ".join(f"{lvl}={n}" for lvl, n in sorted(report.error_levels.items()))
    )
    if report.error_types:
        out.append("")
        out.append(f"  {'count':>6}  {'level':<8}  type")
        for (level, label), count in report.error_types.most_common(top):
            out.append(f"  {count:>6}  {level:<8}  {label}")
        hidden = len(report.error_types) - top
        if hidden > 0:
            out.append(f"  … {hidden} more type(s); raise top to see them")

    if report.unique_errors:
        out.append("")
        grouping = (
            "each error line on its own"
            if report.window < 0
            else f"lines within {report.window:g}s grouped"
        )
        out.append(
            f"UNIQUE ERRORS ({len(report.unique_errors)} distinct; "
            f"{report.incident_count} incident(s) from "
            f"{report.error_line_count} error line(s); {grouping})"
        )
        for i, unique in enumerate(report.unique_errors[:top], start=1):
            out.append(
                f"  #{i}  x{unique.count}   "
                f"first {unique.first:%m-%d %H:%M:%S}  "
                f"last {unique.last:%m-%d %H:%M:%S}"
            )
            for level, logger_name, sig in unique.lines:
                short_logger = logger_name.rsplit(".", 1)[-1]
                out.append(
                    f"      {level:<8} {short_logger:<16} {_clip(sig)}"
                )
        hidden = len(report.unique_errors) - top
        if hidden > 0:
            out.append(f"  … {hidden} more unique error(s)")

    return "\n".join(out)