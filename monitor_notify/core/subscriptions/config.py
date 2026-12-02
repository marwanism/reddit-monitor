"""Configuration for the subscriptions module.

All values are read from the environment. This module is imported by
the subscriptions package and by nothing else; the framework's config
only declares the ENABLE_SUBSCRIPTIONS toggle.
"""
from __future__ import annotations

import os

from ..exceptions import ConfigError


def _str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


STRIPE_API_KEY = _str("STRIPE_API_KEY")
STRIPE_WEBHOOK_SECRET = _str("STRIPE_WEBHOOK_SECRET")
STRIPE_RECURRING_PRICE_ID = _str("STRIPE_RECURRING_PRICE_ID")
STRIPE_ONE_TIME_PRICE_ID = _str("STRIPE_ONE_TIME_PRICE_ID")
STRIPE_WEBHOOK_PORT = _int("STRIPE_WEBHOOK_PORT", 3000)

DISCORD_INVITE_URL = _str("DISCORD_INVITE_URL")
ADMIN_CHANNEL_ID = _str("ADMIN_CHANNEL_ID")
SUBSCRIPTION_CHANNEL_ID = _str("SUBSCRIPTION_CHANNEL_ID")

# Fail fast when the module is loaded without the minimum required
# configuration. This catches a deploy that flips ENABLE_SUBSCRIPTIONS=1
# without providing the Stripe keys, which would otherwise produce a
# silently broken checkout flow (sub_price = 0.0, no checkout URLs).
if not STRIPE_API_KEY:
    raise ConfigError(
        "ENABLE_SUBSCRIPTIONS=1 but STRIPE_API_KEY is not set."
    )
if not STRIPE_RECURRING_PRICE_ID:
    raise ConfigError(
        "ENABLE_SUBSCRIPTIONS=1 but STRIPE_RECURRING_PRICE_ID is not set."
    )