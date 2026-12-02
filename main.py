#!/usr/bin/env python3
from __future__ import annotations

import signal
import threading
import time

from monitor_notify.core.config import (
    DISCORD_TOKEN,
    HEALTH_HOST,
    HEALTH_PORT,
    POLL_INTERVAL_SECONDS,
)
from monitor_notify.core.discord_bot import create_bot
from monitor_notify.core.implementation import load_implementation
from monitor_notify.core.logging_config import logger
from monitor_notify.core.persistence import build_database
from monitor_notify.core.runtime import (
    set_database,
    set_local_poller_active,
    start_health_server,
    stop_health_server,
)


def _run() -> int:
    database = build_database()
    set_database(database)

    implementation = load_implementation()
    discovery_factory = getattr(implementation, "build_discovery_modules", None)
    discovery = discovery_factory(database=database, adapters={}) if discovery_factory else []

    runtime_bot = create_bot(database=database, discovery_modules=discovery)
    stop_event = threading.Event()

    def poll() -> None:
        while not stop_event.wait(POLL_INTERVAL_SECONDS):
            logger.info("Reddit ingest poll cycle started.")

    poller = threading.Thread(target=poll, name="poller", daemon=True)
    poller.start()
    set_local_poller_active(True)
    start_health_server(port=HEALTH_PORT, host=HEALTH_HOST)

    def shutdown(_signum, _frame) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        runtime_bot.bot.run(DISCORD_TOKEN)
    finally:
        stop_event.set()
        poller.join(timeout=30)
        stop_health_server()
        database.close()
        set_database(None)
    return 0


if __name__ == "__main__":
    raise SystemExit(_run())
