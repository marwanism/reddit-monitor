#!/usr/bin/env python3
"""Entry point for a monitor-notify application.

Dispatches on SERVICE_ROLE:

  combined   Discord client, poller, and alert consumer in one process
             with a SQLite backend. No lease; the single process owns
             every write.

  discord    Discord client and alert consumer. Runs a browser for
             command-time lookups (search, watch). No poller.

  monitor    Poller(s) for the sources declared by the implementation,
             with a Postgres backend and per-source leases. No Discord.

The implementation is loaded from `implementations/<IMPLEMENTATION>/`
by the framework, not by this file. See monitor_notify.core.implementation
for the required shape.
"""

from __future__ import annotations

import signal
import threading

from monitor_notify.core.browser.session_manager import (
    build_default_session_manager,
)
from monitor_notify.core.config import (
    BROWSER_HEADLESS,
    BROWSER_PROFILE_PATH,
    DISCORD_TOKEN,
    HEALTH_HOST,
    HEALTH_PORT,
    HEALTH_SAMPLE_LOG_DIR,
    LEASE_RELEASE_GRACE_SECONDS,
    LEASE_RENEW_INTERVAL_SECONDS,
    LEASE_STARTUP_DELAY_SECONDS,
    LEASE_TTL_SECONDS,
    POLL_INTERVAL_SECONDS,
    POLL_JITTER_SECONDS,
    POLL_MAX_WORKERS,
    SERVICE_ROLE,
)
from monitor_notify.core.discord_bot import create_bot
from monitor_notify.core.implementation import load_implementation
from monitor_notify.core.logging_config import logger
from monitor_notify.core.notifications import PayloadOnlyNotifier
from monitor_notify.core.observability.health_sampler import (
    start_sampler,
    stop_sampler,
)
from monitor_notify.core.persistence import build_database
from monitor_notify.core.polling.engine import PollingEngine
from monitor_notify.core.polling.lease import LeaseHeartbeat, LeaseManager, make_holder_id
from monitor_notify.core.polling.runner import run_polling_loop
from monitor_notify.core.runtime import (
    set_database,
    set_local_poller_active,
    set_session_manager,
    start_health_server,
    stop_health_server,
)


# ---------------------------------------------------------------------------
# Startup helpers
# ---------------------------------------------------------------------------

def _start_session_manager(profiles):
    manager = build_default_session_manager(
        profiles,
        user_data_dir=BROWSER_PROFILE_PATH,
        headless=BROWSER_HEADLESS,
    )
    manager.start(ready_timeout=180)
    set_session_manager(manager)
    logger.info(
        "Shared browser ready. Sources: %s",
        ", ".join(p.key for p in profiles) or "(none)",
    )
    return manager


def _start_health(manager) -> None:
    try:
        start_sampler(manager, log_dir=HEALTH_SAMPLE_LOG_DIR)
    except Exception:
        logger.exception("Failed to start health sampler.")
    try:
        server = start_health_server(port=HEALTH_PORT, host=HEALTH_HOST)
        if server is None:
            logger.warning("Health endpoint did not start (no session manager?).")
        else:
            logger.info(
                "Health endpoint listening on %s:%s", HEALTH_HOST, HEALTH_PORT,
            )
    except Exception:
        logger.exception("Failed to start health endpoint.")


def _stop_all(manager) -> None:
    try:
        stop_sampler()
    except Exception:
        logger.exception("Failed to stop health sampler.")
    try:
        stop_health_server()
    except Exception:
        logger.exception("Failed to stop health endpoint.")
    if manager is not None:
        try:
            manager.stop()
        except Exception:
            logger.exception("Failed to stop browser session manager.")
    set_session_manager(None)


def _build_lease_managers(database, profiles):
    """Construct one LeaseManager per source, or return empty dict when
    the backend has no lease repository (SQLite / combined mode)."""
    if database.leases is None:
        return {}
    holder_id = make_holder_id()
    leases = {}
    for profile in profiles:
        leases[profile.key] = LeaseManager(
            group_key=profile.key,
            repository=database.leases,
            holder_id=holder_id,
            startup_delay_seconds=LEASE_STARTUP_DELAY_SECONDS,
            ttl_seconds=LEASE_TTL_SECONDS,
            release_grace_seconds=LEASE_RELEASE_GRACE_SECONDS,
        )
    return leases


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------

def _run_combined() -> int:
    database = build_database()
    set_database(database)

    implementation = load_implementation()
    profiles = list(implementation.build_sources())
    manager = _start_session_manager(profiles)
    database.sources.ensure(profiles)

    adapters = implementation.build_adapters(manager)
    evaluators = implementation.build_evaluators()

    discovery_factory = getattr(implementation, "build_discovery_modules", None)
    discovery = (
        discovery_factory(database=database, adapters=adapters)
        if discovery_factory is not None
        else []
    )

    runtime_bot = create_bot(database=database, discovery_modules=discovery)

    # The engine shares the bot's notifier so payloads built by the
    # poller are shaped identically to payloads built by the Discord
    # consumer.
    engine = PollingEngine(
        database=database,
        session_manager=manager,
        adapters=adapters,
        evaluators=evaluators,
        notifier=runtime_bot.notifier,
        lease_managers=None,
        max_source_workers=POLL_MAX_WORKERS,
    )

    stop_event = threading.Event()
    poller_thread = threading.Thread(
        target=run_polling_loop,
        args=(engine, stop_event),
        kwargs={
            "interval_seconds": POLL_INTERVAL_SECONDS,
            "jitter_seconds": POLL_JITTER_SECONDS,
        },
        name="poller",
        daemon=True,
    )
    poller_thread.start()

    _start_health(manager)
    set_local_poller_active(True)

    try:
        runtime_bot.bot.run(DISCORD_TOKEN)
    finally:
        logger.info("Combined role shutting down.")
        stop_event.set()
        poller_thread.join(timeout=30)
        _stop_all(manager)
        database.close()
        set_database(None)
    return 0


def _run_discord() -> int:
    database = build_database()
    set_database(database)

    implementation = load_implementation()
    profiles = list(implementation.build_sources())
    manager = _start_session_manager(profiles)
    database.sources.ensure(profiles)

    adapters = implementation.build_adapters(manager)

    discovery_factory = getattr(implementation, "build_discovery_modules", None)
    discovery = (
        discovery_factory(database=database, adapters=adapters)
        if discovery_factory is not None
        else []
    )

    runtime_bot = create_bot(database=database, discovery_modules=discovery)

    _start_health(manager)
    set_local_poller_active(False)

    try:
        runtime_bot.bot.run(DISCORD_TOKEN)
    finally:
        logger.info("Discord role shutting down.")
        _stop_all(manager)
        database.close()
        set_database(None)
    return 0


def _run_monitor() -> int:
    database = build_database()
    set_database(database)

    implementation = load_implementation()
    profiles = list(implementation.build_sources())
    manager = _start_session_manager(profiles)
    database.sources.ensure(profiles)

    adapters = implementation.build_adapters(manager)
    evaluators = implementation.build_evaluators()

    leases = _build_lease_managers(database, profiles)
    heartbeat: LeaseHeartbeat | None = None
    if leases:
        heartbeat = LeaseHeartbeat(
            leases, interval_seconds=LEASE_RENEW_INTERVAL_SECONDS,
        )
        heartbeat.start()
        logger.info(
            "Lease heartbeat started for %d source(s).", len(leases),
        )

    engine = PollingEngine(
        database=database,
        session_manager=manager,
        adapters=adapters,
        evaluators=evaluators,
        notifier=PayloadOnlyNotifier(),
        lease_managers=leases or None,
        max_source_workers=POLL_MAX_WORKERS,
    )

    stop_event = threading.Event()
    poller_thread = threading.Thread(
        target=run_polling_loop,
        args=(engine, stop_event),
        kwargs={
            "interval_seconds": POLL_INTERVAL_SECONDS,
            "jitter_seconds": POLL_JITTER_SECONDS,
        },
        name="poller",
        daemon=True,
    )
    poller_thread.start()

    _start_health(manager)
    set_local_poller_active(True)

    def _request_stop(_signum, _frame):
        logger.info("Monitor shutdown requested.")
        stop_event.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    try:
        stop_event.wait()
    finally:
        logger.info("Monitor role shutting down.")
        if heartbeat is not None:
            heartbeat.stop()
        for lease in leases.values():
            try:
                if lease.holds_lease:
                    lease.release(reason="shutdown")
            except Exception:
                logger.exception(
                    "Failed to release lease %s during shutdown",
                    lease.group_key,
                )
        poller_thread.join(timeout=30)
        _stop_all(manager)
        database.close()
        set_database(None)
    return 0


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

def main() -> int:
    logger.info(
        "monitor-notify starting: role=%s backend=%s implementation=%s",
        SERVICE_ROLE,
        __import__("monitor_notify.core.config", fromlist=["DATABASE_BACKEND"]).DATABASE_BACKEND,
        __import__("monitor_notify.core.config", fromlist=["IMPLEMENTATION"]).IMPLEMENTATION or "(none)",
    )

    if SERVICE_ROLE == "monitor":
        return _run_monitor()
    if SERVICE_ROLE == "discord":
        return _run_discord()
    return _run_combined()


if __name__ == "__main__":
    raise SystemExit(main())