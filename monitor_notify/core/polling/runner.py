"""Loop runner for the polling engine.

Calls `engine.poll_once()` on a fixed interval with optional jitter.
Two containers with the same interval and no jitter will drift into
lockstep over time; adding jitter to every round avoids that.

The runner is used by main.py in two places:

  * The `combined` role spawns a daemon thread running this loop.
  * The `monitor` role does the same, in its own process.

The Discord role does not run this loop; it has no poller.
"""
from __future__ import annotations

import logging
import random
import threading
import time

from .engine import PollingEngine

logger = logging.getLogger(__name__)


def run_polling_loop(
    engine: PollingEngine,
    stop_event: threading.Event,
    *,
    interval_seconds: float,
    jitter_seconds: float = 0.0,
) -> None:
    """Run `engine.poll_once()` until `stop_event` is set.

    Sleeps for the remainder of the interval after each round, plus a
    random jitter in [0, jitter_seconds). If the round takes longer
    than the interval, the next round starts immediately rather than
    queuing up missed rounds.
    """
    interval = max(0.01, float(interval_seconds))
    jitter = max(0.0, float(jitter_seconds))

    logger.info(
        "Polling loop started: interval=%.2fs jitter=%.2fs", interval, jitter,
    )

    while not stop_event.is_set():
        round_started = time.monotonic()
        try:
            engine.poll_once()
        except Exception:
            logger.exception("Unhandled exception during polling round.")

        elapsed = time.monotonic() - round_started
        sleep_for = interval - elapsed
        if jitter > 0:
            sleep_for += random.uniform(0, jitter)
        if sleep_for < 0.01:
            sleep_for = 0.01

        if stop_event.wait(sleep_for):
            break

    logger.info("Polling loop stopped.")