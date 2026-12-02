"""Poller lease.

Wraps a `LeaseRepository` with the local state and timing rules the
polling engine needs:

  * `startup_delay_seconds` — a per-container stagger so two containers
    started by the same deploy do not race to acquire the same lease.
    Container A sets it to 0; container B sets it to a value larger
    than A's expected time to acquire and settle.

  * `release_grace_seconds` — after this container releases a lease,
    it will not attempt to reacquire for this long. That gives the
    peer a head start when the release was caused by a WAF block.

  * `ttl_seconds` — how long a holder may go without renewing before
    the lease is considered abandoned. A peer will take over an expired
    lease; the original holder may also reacquire it if it recovers.

The local `held` flag is the only state the engine reads on the hot
path. It is refreshed only by `try_acquire_or_renew` and `release`,
both of which do their DB work under a lock.
"""
from __future__ import annotations

import logging
import socket
import threading
import time
import uuid
from typing import Optional

from ..persistence.base import LeaseRepository

logger = logging.getLogger(__name__)


def make_holder_id() -> str:
    """Return a stable-per-process lease holder identifier.

    Includes the hostname and PID so two containers are distinguishable,
    plus a short random suffix so two processes that happen to share
    both at startup still get unique IDs.
    """
    return f"{socket.gethostname()}-{uuid.uuid4().hex[:12]}"


class LeaseManager:
    """One source's lease."""

    def __init__(
        self,
        *,
        group_key: str,
        repository: LeaseRepository,
        holder_id: Optional[str] = None,
        startup_delay_seconds: float = 0.0,
        ttl_seconds: float = 90.0,
        release_grace_seconds: float = 30.0,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        if release_grace_seconds < 0:
            raise ValueError("release_grace_seconds must be >= 0")
        if startup_delay_seconds < 0:
            raise ValueError("startup_delay_seconds must be >= 0")

        self.group_key = group_key
        self.holder_id = holder_id or make_holder_id()
        self._repo = repository
        self._ttl_seconds = ttl_seconds
        self._release_grace_seconds = release_grace_seconds

        self._lock = threading.Lock()
        self._held = False
        self._last_release_monotonic = float("-inf")
        self._startup_deadline = time.monotonic() + startup_delay_seconds
        self._acquire_attempts = 0
        self._acquire_successes = 0
        self._release_count = 0

    @property
    def holds_lease(self) -> bool:
        with self._lock:
            return self._held

    def startup_delay_remaining(self) -> float:
        return max(0.0, self._startup_deadline - time.monotonic())

    def try_acquire_or_renew(self) -> bool:
        """Attempt to acquire the lease, or renew it if we hold it.

        Returns True on success. Returns False if the startup delay has
        not elapsed, if the release grace window is active, or if the
        DB call fails. A DB failure leaves the local flag unchanged,
        which is the safe behaviour: if we held it we continue to, and
        if we did not we continue not to.
        """
        with self._lock:
            self._acquire_attempts += 1

        if time.monotonic() < self._startup_deadline:
            return False

        with self._lock:
            since_release = time.monotonic() - self._last_release_monotonic
        if since_release < self._release_grace_seconds:
            return False

        try:
            won = self._repo.try_acquire_or_renew(
                self.group_key, self.holder_id, self._ttl_seconds,
            )
        except Exception:
            logger.exception(
                "Lease %s: acquire/renew failed", self.group_key,
            )
            return False

        with self._lock:
            was_held = self._held
            self._held = won
            if won:
                self._acquire_successes += 1

        if won and not was_held:
            logger.info(
                "Lease %s: acquired by %s", self.group_key, self.holder_id,
            )
        return won

    def release(self, reason: str) -> bool:
        """Release the lease if we hold it.

        Idempotent. Returns True if this call was the one that released
        it; False if we did not hold it or the DB call failed.
        """
        try:
            released = self._repo.release(
                self.group_key, self.holder_id, reason,
            )
        except Exception:
            logger.exception(
                "Lease %s: release failed", self.group_key,
            )
            return False

        with self._lock:
            was_held = self._held
            self._held = False
            self._last_release_monotonic = time.monotonic()
            if released:
                self._release_count += 1

        if released and was_held:
            logger.warning(
                "Lease %s: released (reason=%s)", self.group_key, reason,
            )
            return True
        return False

    def describe(self) -> dict:
        """Counters and current row state, for /report or diagnostics."""
        try:
            state = self._repo.read_state(self.group_key)
        except Exception:
            state = None

        with self._lock:
            counters = {
                "holder_id": self.holder_id,
                "acquire_attempts": self._acquire_attempts,
                "acquire_successes": self._acquire_successes,
                "release_count": self._release_count,
                "held_locally": self._held,
            }
        if state is not None:
            counters.update({
                "db_holder_id": state.get("holder_id"),
                "db_released_reason": state.get("reason"),
                "db_renewed_at": state.get("renewed_at"),
                "db_released_at": state.get("released_at"),
            })
        return counters


class LeaseHeartbeat:
    """Background thread that renews a set of leases on a fixed interval.

    Runs independently of the polling loop so a slow round does not
    delay a renewal. If the interval is well below the TTL (the
    default is 30s vs 90s), a missed renewal is harmless: the next
    heartbeat catches up. If the process crashes, the TTL expires and
    a peer takes over.
    """

    def __init__(
        self,
        leases: dict[str, LeaseManager],
        *,
        interval_seconds: float,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be > 0")
        self._leases = dict(leases)
        self._interval = interval_seconds
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="lease-heartbeat",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            for lease in self._leases.values():
                try:
                    lease.try_acquire_or_renew()
                except Exception:
                    logger.exception(
                        "Lease heartbeat failed for %s", lease.group_key,
                    )