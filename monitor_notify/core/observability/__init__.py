"""Observability layer.

Three components:

  - call_audit (committed earlier): append-only ledger of every outbound
    source call.
  - health_sampler + health_aggregator: in-process and cross-container
    health history for the /report command.
  - health: the HTTP endpoint Railway's healthcheck and the aggregator
    both reach.

The log ring buffer (committed with logging_config) is consumed by the
log analysis piece of /report.
"""

from .call_audit import SourceCallAudit
from .health import build_health_snapshot, start_health_server
from .health_aggregator import (
    ContainerSamples,
    build_fleet_aggregate_section,
    compute_fleet_coverage,
    fetch_all_peers,
    local_samples,
)
from .health_sampler import (
    HealthSample,
    HealthSampler,
    get_sampler,
    start_sampler,
    stop_sampler,
)
from .log_analysis import (
    LogReport,
    analyse as analyse_logs,
    format_log_report,
)
from .reporting import (
    build_duty_cycle_section,
    build_fleet_health_report,
    build_health_report,
    build_log_report,
)

__all__ = [
    "ContainerSamples",
    "HealthSample",
    "HealthSampler",
    "LogReport",
    "SourceCallAudit",
    "analyse_logs",
    "build_duty_cycle_section",
    "build_fleet_aggregate_section",
    "build_fleet_health_report",
    "build_health_report",
    "build_health_snapshot",
    "build_log_report",
    "compute_fleet_coverage",
    "fetch_all_peers",
    "format_log_report",
    "get_sampler",
    "local_samples",
    "start_health_server",
    "start_sampler",
    "stop_sampler",
]