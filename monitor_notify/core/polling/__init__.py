"""Polling engine, lease coordination, and the loop runner.

The engine is the framework's hot path: it loads active watches from
the database, groups them by source, fetches each source's watches via
its adapter, runs the evaluator on every observation, and enqueues
notifications for the ones the evaluator says to send. It then persists
the latest observation and the adapter's internal state for every watch
it successfully processed.

Lease coordination is layered on top. When the backend supports leases
(Postgres only), the engine only polls a source whose lease this
container currently holds. When a source goes blocked during a round,
the engine releases its lease so a peer container can take over
immediately rather than waiting out the TTL.

The runner is a small function that calls `poll_once` on a fixed
interval with jitter, so multiple containers do not synchronize their
cycles.
"""

from .engine import PollingEngine, PollingRoundSummary
from .lease import LeaseHeartbeat, LeaseManager, make_holder_id
from .runner import run_polling_loop

__all__ = [
    "LeaseHeartbeat",
    "LeaseManager",
    "PollingEngine",
    "PollingRoundSummary",
    "make_holder_id",
    "run_polling_loop",
]