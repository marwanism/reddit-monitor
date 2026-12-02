"""Cross-container health aggregation for the /report command.

Fetches HealthSample lists from peer containers over the private
network, merges them with the local container's samples, and produces
a fleet-wide duty-cycle report.

Two report layers:

  - Per-container: the duty-cycle summary of one container's samples.
  - Fleet aggregate: bucketed by the sampler interval, computing the
    fraction of time during which at least one POLLING container was
    healthy. Non-polling roles (notably `discord`) are excluded from
    the aggregate because they are always healthy by construction; they
    appear in the per-container section so their own health is visible.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..config import CONTAINER_ID, MONITOR_PEER_URLS, SERVICE_ROLE
from .health_sampler import HealthSample, get_sampler

logger = logging.getLogger(__name__)

PEER_FETCH_TIMEOUT_SECONDS = 5.0
MAX_PEER_FETCH_WORKERS = 8

# Roles whose container actually polls a source. A `discord` container
# never does; it is always healthy and would trivially satisfy the
# aggregate's "at least one healthy" condition.
POLLING_ROLES = frozenset({"monitor", "combined"})


@dataclass
class ContainerSamples:
    container_id: str
    source_url: Optional[str]  # None for the local container
    interval_seconds: float
    samples: List[HealthSample] = field(default_factory=list)
    role: Optional[str] = None
    error: Optional[str] = None

    @property
    def reachable(self) -> bool:
        return self.error is None

    @property
    def is_polling(self) -> bool:
        """Whether this container's samples count toward the aggregate.

        An unknown role is included conservatively, so a peer that does
        not report its role is never silently excluded.
        """
        if self.role is None:
            return True
        return self.role in POLLING_ROLES


def _fetch_one(
    url: str, *, timeout: float = PEER_FETCH_TIMEOUT_SECONDS,
) -> ContainerSamples:
    endpoint = url.rstrip("/") + "/report/health"
    try:
        request = urllib.request.Request(
            endpoint, headers={"accept": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return ContainerSamples(
            container_id=url, source_url=url,
            interval_seconds=0.0, error=f"HTTP {exc.code}",
        )
    except Exception as exc:
        return ContainerSamples(
            container_id=url, source_url=url,
            interval_seconds=0.0, error=str(exc),
        )

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        return ContainerSamples(
            container_id=url, source_url=url,
            interval_seconds=0.0, error=f"JSON decode: {exc}",
        )

    raw_samples = payload.get("samples") or []
    samples: List[HealthSample] = []
    for entry in raw_samples:
        try:
            samples.append(HealthSample.from_json_line(json.dumps(entry)))
        except Exception:
            continue

    raw_role = payload.get("service_role")
    return ContainerSamples(
        container_id=str(payload.get("container_id") or url),
        source_url=url,
        interval_seconds=float(payload.get("interval_seconds") or 0.0),
        samples=samples,
        role=(str(raw_role).strip().lower() if raw_role else None),
    )


def fetch_all_peers(peer_urls: List[str]) -> List[ContainerSamples]:
    """Fetch every peer in parallel. Never raises; failures recorded."""
    if not peer_urls:
        return []

    results: List[ContainerSamples] = []
    workers = min(MAX_PEER_FETCH_WORKERS, max(1, len(peer_urls)))
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="health-peer",
    ) as executor:
        futures = {executor.submit(_fetch_one, url): url for url in peer_urls}
        for future in as_completed(futures):
            url = futures[future]
            try:
                results.append(future.result())
            except Exception as exc:
                results.append(ContainerSamples(
                    container_id=url, source_url=url,
                    interval_seconds=0.0, error=str(exc),
                ))
    results.sort(key=lambda c: c.container_id)
    return results


def local_samples() -> ContainerSamples:
    sampler = get_sampler()
    if sampler is None:
        return ContainerSamples(
            container_id=CONTAINER_ID,
            source_url=None,
            interval_seconds=0.0,
            role=SERVICE_ROLE,
            error="local sampler is not running",
        )
    return ContainerSamples(
        container_id=CONTAINER_ID,
        source_url=None,
        interval_seconds=sampler.interval_seconds,
        samples=sampler.samples(),
        role=SERVICE_ROLE,
    )


def compute_fleet_coverage(
    containers: List[ContainerSamples],
    *,
    bucket_seconds: float = 5.0,
) -> Dict[str, Any]:
    """Return fleet-wide coverage over polling containers only."""
    polling = [c for c in containers if c.reachable and c.samples and c.is_polling]
    empty_result = {
        "bucket_seconds": bucket_seconds,
        "total_buckets": 0,
        "any_healthy_buckets": 0,
        "all_healthy_buckets": 0,
        "all_known_blocked_buckets": 0,
        "polling_containers": [c.container_id for c in polling],
        "per_container": {},
    }
    if not polling:
        return empty_result

    all_ts = [s.ts for c in polling for s in c.samples]
    if not all_ts:
        return empty_result

    t_min = min(all_ts)
    t_max = max(all_ts)
    total_buckets = int((t_max - t_min) / bucket_seconds) + 1

    healthy_by_container: Dict[str, Dict[int, bool]] = {}
    covered_by_container: Dict[str, Dict[int, bool]] = {}
    for c in polling:
        healthy: Dict[int, bool] = {}
        covered: Dict[int, bool] = {}
        for s in c.samples:
            b = int((s.ts - t_min) / bucket_seconds)
            covered[b] = True
            if s.state == "healthy":
                healthy[b] = True
        healthy_by_container[c.container_id] = healthy
        covered_by_container[c.container_id] = covered

    any_healthy = all_healthy = all_known_blocked = 0
    for b in range(total_buckets):
        covering = [cid for cid, cov in covered_by_container.items() if cov.get(b)]
        if not covering:
            continue
        healthy_here = [cid for cid in covering if healthy_by_container[cid].get(b)]
        if healthy_here:
            any_healthy += 1
        if len(healthy_here) == len(covering) and healthy_here:
            all_healthy += 1
        if not healthy_here:
            all_known_blocked += 1

    per_container: Dict[str, Dict[str, Any]] = {}
    for c in polling:
        covered = len(covered_by_container[c.container_id])
        healthy = len(healthy_by_container[c.container_id])
        per_container[c.container_id] = {
            "buckets_covered": covered,
            "healthy_buckets": healthy,
            "fraction": (healthy / covered) if covered else 0.0,
        }

    return {
        "bucket_seconds": bucket_seconds,
        "total_buckets": total_buckets,
        "any_healthy_buckets": any_healthy,
        "all_healthy_buckets": all_healthy,
        "all_known_blocked_buckets": all_known_blocked,
        "polling_containers": [c.container_id for c in polling],
        "per_container": per_container,
    }


def _fmt_duration(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.1f}h"
    if seconds >= 120:
        return f"{seconds / 60:.1f}m"
    return f"{seconds:.1f}s"


def build_fleet_aggregate_section(containers: List[ContainerSamples]) -> str:
    """Return the FLEET AGGREGATE section as text."""
    out: List[str] = ["FLEET AGGREGATE"]
    out.append(f"  Containers reporting: {len(containers)}")
    for c in containers:
        reachable = "ok" if c.reachable else f"unreachable ({c.error})"
        role = c.role or "unknown"
        aggregate_marker = "polling" if c.is_polling else "not polling"
        out.append(
            f"    {c.container_id:<40} role={role:<10} "
            f"samples={len(c.samples):>6}  {aggregate_marker}  {reachable}"
        )

    coverage = compute_fleet_coverage(containers)
    total = coverage["total_buckets"]
    polling_ids = coverage.get("polling_containers") or []

    if not polling_ids:
        out.append("")
        out.append(
            "  No polling containers are reporting. The aggregate needs "
            "at least one monitor with samples to compute fleet coverage."
        )
        return "\n".join(out)

    if total == 0:
        out.append("")
        out.append("  Not enough samples to compute fleet coverage.")
        return "\n".join(out)

    bucket_seconds = coverage["bucket_seconds"]
    out.append("")
    out.append(
        f"  Aggregate over {len(polling_ids)} polling container(s): "
        f"{', '.join(polling_ids)}"
    )
    out.append(f"  Bucket size: {bucket_seconds:g}s")
    out.append(f"  Buckets analysed: {total}")
    out.append(
        f"  At least one healthy: "
        f"{100 * coverage['any_healthy_buckets'] / total:5.2f}%  "
        f"(~{_fmt_duration(coverage['any_healthy_buckets'] * bucket_seconds)})"
    )
    out.append(
        f"  All reporting healthy: "
        f"{100 * coverage['all_healthy_buckets'] / total:5.2f}%  "
        f"(~{_fmt_duration(coverage['all_healthy_buckets'] * bucket_seconds)})"
    )
    out.append(
        f"  All reporting blocked: "
        f"{100 * coverage['all_known_blocked_buckets'] / total:5.2f}%  "
        f"(~{_fmt_duration(coverage['all_known_blocked_buckets'] * bucket_seconds)})"
    )
    out.append("")
    out.append("  Per polling container:")
    for cid, stats in sorted(coverage["per_container"].items()):
        frac = stats["fraction"]
        out.append(
            f"    {cid:<40} {100 * frac:5.2f}% healthy "
            f"({stats['healthy_buckets']}/{stats['buckets_covered']} buckets)"
        )

    out.append("")
    out.append(
        "  note: 'at least one healthy' is the fleet-wide uptime over "
        "containers whose role polls the source. Non-polling roles are "
        "excluded because including them would make the metric trivially "
        "100%."
    )
    return "\n".join(out)


def all_peer_urls() -> tuple[str, ...]:
    """Return the configured peer URLs (from config)."""
    return MONITOR_PEER_URLS