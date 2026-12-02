"""Stripe helpers for the subscriptions module.

Wraps the operations the bot needs:

  - finding or creating a Stripe customer for a Discord user
  - creating a checkout session (auto-renewal or one month)
  - cancelling a user's active subscriptions at period end
  - reading the recurring price for display in command descriptions

All Stripe SDK calls are synchronous. Callers wrap them in
`asyncio.to_thread` so the Discord event loop is not blocked.

Behaviour note: the sibling PokeTracker project looked up the customer
id only in an in-memory cache populated during a checkout flow. After
a bot restart, `/unsubscribe` silently reported "no active
subscription" for every user. `find_stripe_customer_id` below searches
Stripe when the cache misses, so the behaviour is correct across
restarts. The search uses the `discord_user_id` metadata that is set on
every customer this module creates.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

import stripe

from ..exceptions import ConfigError
from .config import STRIPE_API_KEY, STRIPE_RECURRING_PRICE_ID
from .state import get_cached_customer_id, set_cached_customer_id

logger = logging.getLogger(__name__)

stripe.api_key = STRIPE_API_KEY

# Stripe's error base class. Modern stripe-python exposes
# `stripe.StripeError`; older versions used `stripe.error.StripeError`.
# We accept either so the module works across the pinned range.
try:
    _StripeError = stripe.StripeError  # type: ignore[attr-defined]
except AttributeError:  # pragma: no cover
    _StripeError = stripe.error.StripeError  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Customer lookup / creation
# ---------------------------------------------------------------------------

def find_stripe_customer_id(discord_user_id: int) -> Optional[str]:
    """Return the Stripe customer id for a Discord user, or None.

    Never creates a customer. Checks the cache first, then searches
    Stripe by the discord_user_id metadata field that every customer
    created by this module carries. Caches the result on a hit.
    """
    cached = get_cached_customer_id(discord_user_id)
    if cached:
        return cached

    try:
        results = stripe.Customer.search(
            query=f"metadata['discord_user_id']:'{discord_user_id}'",
            limit=1,
        )
    except _StripeError:
        logger.exception(
            "Stripe customer lookup failed for user %s", discord_user_id,
        )
        return None

    if not results.data:
        return None

    customer_id = results.data[0].id
    set_cached_customer_id(discord_user_id, customer_id)
    return customer_id


def get_or_create_stripe_customer(discord_user_id: int) -> str:
    """Return the customer id for a user, creating one if needed."""
    existing = find_stripe_customer_id(discord_user_id)
    if existing:
        return existing

    try:
        customer = stripe.Customer.create(
            metadata={"discord_user_id": str(discord_user_id)},
        )
    except _StripeError as exc:
        raise RuntimeError(
            f"Stripe rejected customer creation: {exc}"
        ) from exc

    set_cached_customer_id(discord_user_id, customer.id)
    return customer.id


# ---------------------------------------------------------------------------
# Checkout
# ---------------------------------------------------------------------------

def create_checkout_session(
    discord_user_id: int,
    *,
    price_id: Optional[str] = None,
    cancel_at: Optional[int] = None,
    success_url: str,
    cancel_url: Optional[str] = None,
):
    """Create a Stripe Checkout session for a subscription.

    `cancel_at` is a Unix timestamp; when set, the subscription is
    scheduled to end at that time. Used by the "one month, no
    auto-renewal" flow.

    Returns the Session object; the caller reads `.url` for the payment
    link.
    """
    customer_id = get_or_create_stripe_customer(discord_user_id)
    price_id = price_id or STRIPE_RECURRING_PRICE_ID

    session_kwargs = {
        "customer": customer_id,
        "line_items": [{"price": price_id, "quantity": 1}],
        "mode": "subscription",
        "success_url": success_url,
        "cancel_url": cancel_url or success_url,
        "metadata": {"discord_user_id": str(discord_user_id)},
        # Stripe requires this to be no more than 24h out; 23h leaves a
        # small margin against clock skew between us and Stripe.
        "expires_at": int(time.time()) + 23 * 60 * 60,
    }

    subscription_data: dict = {
        "metadata": {"discord_user_id": str(discord_user_id)},
    }
    if cancel_at is not None:
        subscription_data["cancel_at"] = cancel_at
    session_kwargs["subscription_data"] = subscription_data

    return stripe.checkout.Session.create(**session_kwargs)


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------

def cancel_stripe_subscriptions(discord_user_id: int) -> int:
    """Cancel every active subscription for the user at period end.

    Returns the number of subscriptions modified. Returns 0 when the
    user has no customer record (i.e. they never subscribed) or when
    Stripe reports no active subscriptions.
    """
    customer_id = find_stripe_customer_id(discord_user_id)
    if not customer_id:
        return 0

    count = 0
    try:
        subs = stripe.Subscription.list(
            customer=customer_id, status="active", limit=10,
        )
        for sub in subs.auto_paging_iter():
            stripe.Subscription.modify(sub.id, cancel_at_period_end=True)
            count += 1
    except _StripeError:
        logger.exception(
            "Stripe cancellation failed for user %s", discord_user_id,
        )
    return count


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def get_stripe_subscription_price(price_id: str) -> float:
    """Return the monthly price in USD for a Stripe price id, or 0.0.

    Used at import time for the /subscribe command description. Any
    failure (missing price, wrong currency, network error) returns 0.0;
    the command still works, only the display price is wrong.
    """
    try:
        price = stripe.Price.retrieve(price_id)
    except _StripeError:
        logger.warning(
            "Could not retrieve Stripe price %s for display.", price_id,
        )
        return 0.0
    if not price or price.unit_amount is None:
        return 0.0
    if price.currency != "usd":
        return float(price.unit_amount) / 100.0
    return float(price.unit_amount) / 100.0


try:
    sub_price = get_stripe_subscription_price(STRIPE_RECURRING_PRICE_ID)
except Exception:  # pragma: no cover - defensive
    sub_price = 0.0