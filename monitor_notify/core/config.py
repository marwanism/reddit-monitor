"""Framework configuration.

Reads from environment variables at import time. Validates that the
combination of SERVICE_ROLE, DATABASE_BACKEND, and IMPLEMENTATION is
coherent before any runtime code runs.

Implementation-specific configuration lives in
``implementations/<name>/config.py`` and is imported by the
implementation's own adapter/evaluator modules. The framework never
reads implementation config directly.
"""
from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

from .exceptions import ConfigError


_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_ENV_FILE = _PROJECT_ROOT / ".env"
if _ENV_FILE.is_file():
    load_dotenv(dotenv_path=_ENV_FILE)


# ---------------------------------------------------------------------------
# Env-var helpers
# ---------------------------------------------------------------------------

def _str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _required_str(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(f"Required environment variable {name} is not set")
    return value


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", ""}


# ---------------------------------------------------------------------------
# Service role
# ---------------------------------------------------------------------------

ServiceRole = Literal["combined", "discord", "monitor"]
DatabaseBackend = Literal["sqlite", "postgres"]


def _parse_service_role() -> ServiceRole:
    raw = _str("SERVICE_ROLE", "combined").lower()
    if raw != "combined":
        raise ConfigError(
            "SERVICE_ROLE must be 'combined' for this application; "
            f"got {raw!r}"
        )
    return "combined"


def _parse_database_backend(service_role: ServiceRole) -> DatabaseBackend:
    raw = _str("DATABASE_BACKEND", "").lower()
    if raw and raw != "sqlite":
        raise ConfigError(
            f"DATABASE_BACKEND must be 'sqlite' for this application; got {raw!r}"
        )
    return "sqlite"


SERVICE_ROLE: ServiceRole = _parse_service_role()
DATABASE_BACKEND: DatabaseBackend = _parse_database_backend(SERVICE_ROLE)


# ---------------------------------------------------------------------------
# Implementation
# ---------------------------------------------------------------------------

# The name of the implementation package under implementations/.
# Required for roles that poll. Discord-only containers do not need it.
IMPLEMENTATION = _str("IMPLEMENTATION")
if SERVICE_ROLE in {"combined", "monitor"} and not IMPLEMENTATION:
    raise ConfigError(
        f"IMPLEMENTATION is required for SERVICE_ROLE={SERVICE_ROLE}"
    )


# ---------------------------------------------------------------------------
# Container identity
# ---------------------------------------------------------------------------

# Used in health reports and lease holder IDs. Railway sets the first
# two; outside Railway we fall back to the hostname and 'local'.
_RAILWAY_SERVICE = _str("RAILWAY_SERVICE_NAME")
_RAILWAY_DEPLOYMENT = _str("RAILWAY_DEPLOYMENT_ID")
_HOSTNAME = socket.gethostname()
CONTAINER_ID = (
    f"{_RAILWAY_SERVICE or _HOSTNAME}@"
    f"{_RAILWAY_DEPLOYMENT or 'local'}"
)


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------

# Required for the roles that create a Discord client. Monitor
# containers do not run Discord and do not need a token.
DISCORD_TOKEN = _str("DISCORD_TOKEN")
if SERVICE_ROLE in {"combined", "discord"} and not DISCORD_TOKEN:
    raise ConfigError(
        f"DISCORD_TOKEN is required for SERVICE_ROLE={SERVICE_ROLE}"
    )

DISCORD_GUILD_ID = _str("DISCORD_GUILD_ID")
DISCORD_OWNER_ID = _str("DISCORD_OWNER_ID")
DISCORD_NEW_CHANNEL_ID = _str("DISCORD_NEW_CHANNEL_ID")
DISCORD_ACTIVE_CHANNEL_ID = _str("DISCORD_ACTIVE_CHANNEL_ID")
DISCORD_ARCHIVE_CHANNEL_ID = _str("DISCORD_ARCHIVE_CHANNEL_ID")
DISCORD_INGEST_CHANNEL_ID = _str("DISCORD_INGEST_CHANNEL_ID")
DISCORD_CONFIG_CHANNEL_ID = _str("DISCORD_CONFIG_CHANNEL_ID")
DISCORD_FEEDER_BOT_ID = _str("DISCORD_FEEDER_BOT_ID")

DEFAULT_MAX_POST_AGE_DAYS = max(1, _int("DEFAULT_MAX_POST_AGE_DAYS", 7))
BACKFILL_MAX_POSTS_PER_FEED = max(1, _int("BACKFILL_MAX_POSTS_PER_FEED", 15))
BACKFILL_NOTIFY = _bool("BACKFILL_NOTIFY", False)
NOTIFY_PING = _bool("NOTIFY_PING", True)
DEV_ALLOW_OWNER_INGEST = _bool("DEV_ALLOW_OWNER_INGEST", False)

# Discord alert polling interval in the consumer loop.
ALERT_CONSUMER_INTERVAL_SECONDS = _float("ALERT_CONSUMER_INTERVAL_SECONDS", 2.0)
ALERT_CONSUMER_BATCH_SIZE = max(1, _int("ALERT_CONSUMER_BATCH_SIZE", 25))
ALERT_CLAIM_TIMEOUT_SECONDS = _float("ALERT_CLAIM_TIMEOUT_SECONDS", 60.0)


# ---------------------------------------------------------------------------
# Database: SQLite
# ---------------------------------------------------------------------------

SQLITE_PATH = _str("SQLITE_PATH", "./data/monitor.db")


# ---------------------------------------------------------------------------
# Database: Postgres
# ---------------------------------------------------------------------------

DATABASE_URL = _str("DATABASE_URL")
if DATABASE_BACKEND == "postgres" and not DATABASE_URL:
    raise ConfigError(
        "DATABASE_URL is required when DATABASE_BACKEND=postgres"
    )

DATABASE_POOL_MIN_SIZE = max(1, _int("DATABASE_POOL_MIN_SIZE", 1))
DATABASE_POOL_MAX_SIZE = max(
    DATABASE_POOL_MIN_SIZE, _int("DATABASE_POOL_MAX_SIZE", 8)
)
DATABASE_POOL_TIMEOUT = _float("DATABASE_POOL_TIMEOUT", 15.0)


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------

# Seconds between poll cycles for each watch group.
POLL_INTERVAL_SECONDS = _float("POLL_INTERVAL_SECONDS", 60.0)
# Additional random jitter added to each cycle to avoid thundering herds.
POLL_JITTER_SECONDS = _float("POLL_JITTER_SECONDS", 5.0)
# Maximum concurrent adapter fetches within a single container.
POLL_MAX_WORKERS = max(1, _int("POLL_MAX_WORKERS", 4))


# ---------------------------------------------------------------------------
# Browser
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Health endpoint
# ---------------------------------------------------------------------------

HEALTH_PORT = _int("HEALTH_PORT", 8081)
HEALTH_HOST = _str("HEALTH_HOST", "0.0.0.0")


# ---------------------------------------------------------------------------
# Observability
# ---------------------------------------------------------------------------

HEALTH_SAMPLE_INTERVAL_SECONDS = _float("HEALTH_SAMPLE_INTERVAL_SECONDS", 5.0)
HEALTH_SAMPLE_LOG_DIR = _str("HEALTH_SAMPLE_LOG_DIR", "./logs/health_samples")

# Peer container base URLs for /report fan-out. Set on the Discord
# container to point at each monitor.