"""Subscription event hooks.

Two entry points, both called by the framework's events module when
ENABLE_SUBSCRIPTIONS is true:

  - `register_subscription_event_handlers(bot)` runs once at startup.
    The button views own their interactions, so there are no
    reaction handlers to register here. The function exists as a
    stable extension point for future subscription-related events.

  - `register_subscription_events_on_ready(bot)` runs inside on_ready.
    It caches the Premium role from the admin channel's guild and
    starts the Stripe webhook server.

The webhook server is a small aiohttp application. It verifies the
Stripe signature against STRIPE_WEBHOOK_SECRET and dispatches three
event types:

  - checkout.session.completed  — grant Premium role
  - payment_intent.succeeded    — grant Premium role (belt and braces)
  - customer.subscription.deleted / subscription_schedule.canceled
                                — remove Premium role
"""
from __future__ import annotations

import logging

import discord
import stripe
from aiohttp import web

from .config import (
    ADMIN_CHANNEL_ID,
    STRIPE_WEBHOOK_PORT,
    STRIPE_WEBHOOK_SECRET,
)
from .discord_helpers import assign_premium_role, remove_premium_role
from .state import set_premium_role

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Webhook server
# ---------------------------------------------------------------------------

async def _start_webhook_server(bot: discord.Client) -> None:
    app = web.Application()
    app.router.add_post(
        "/stripe/webhook",
        lambda request: _handle_stripe_webhook(bot, request),
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", STRIPE_WEBHOOK_PORT)
    await site.start()
    logger.info(
        "Stripe webhook listening on port %s", STRIPE_WEBHOOK_PORT,
    )


async def _handle_stripe_webhook(
    bot: discord.Client, request: web.Request,
) -> web.Response:
    payload = await request.read()
    sig_header = request.headers.get("Stripe-Signature")
    logger.info(
        "Received Stripe webhook payload: %s",
        payload.decode("utf-8", "replace"),
    )

    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, STRIPE_WEBHOOK_SECRET,
        )
        logger.info("Processed Stripe webhook event type: %s", event.get("type"))
    except ValueError as exc:
        logger.warning("Invalid Stripe webhook payload: %s", exc)
        raise web.HTTPBadRequest(text=str(exc))
    except stripe.error.SignatureVerificationError as exc:
        logger.warning("Stripe webhook signature verification failed: %s", exc)
        raise web.HTTPBadRequest(text=str(exc))

    event_type = event["type"]

    if event_type == "checkout.session.completed":
        session = event["data"]["object"]
        discord_user_id = (
            session.get("client_reference_id")
            or session.get("metadata", {}).get("discord_user_id")
        )
        if discord_user_id:
            await assign_premium_role(bot, discord_user_id)

    elif event_type == "payment_intent.succeeded":
        payment_intent = event["data"]["object"]
        customer_id = payment_intent.get("customer")
        if customer_id:
            try:
                customer = stripe.Customer.retrieve(customer_id)
                discord_user_id = customer.get("metadata", {}).get(
                    "discord_user_id",
                )
                if discord_user_id:
                    await assign_premium_role(bot, discord_user_id)
            except stripe.error.StripeError:
                logger.exception(
                    "Stripe payment intent processing failed."
                )

    elif event_type in {
        "customer.subscription.deleted",
        "subscription_schedule.canceled",
    }:
        subscription = event["data"]["object"]
        discord_user_id = subscription.get("metadata", {}).get(
            "discord_user_id",
        )
        if discord_user_id:
            await remove_premium_role(bot, discord_user_id)

    return web.Response(text="OK")


# ---------------------------------------------------------------------------
# Public hooks
# ---------------------------------------------------------------------------

def register_subscription_event_handlers(bot: discord.Client) -> None:
    """Register any non-on_ready event handlers.

    Currently empty: the button views own their interactions and the
    webhook runs as an aiohttp server. The function exists so the
    framework has a stable place to call into when subscriptions are
    enabled, and so a future version can add handlers (e.g. a member
    join hook that re-syncs a subscription) without changing the
    framework's events module.
    """
    logger.debug("Subscription event handlers registered (no-op).")


async def register_subscription_events_on_ready(bot: discord.Client) -> None:
    """Run subscription startup hooks once the bot is ready."""

    # Cache the Premium role from the admin channel's guild.
    if ADMIN_CHANNEL_ID:
        admin_channel = bot.get_channel(int(ADMIN_CHANNEL_ID))
        if admin_channel and getattr(admin_channel, "guild", None):
            role = discord.utils.get(
                admin_channel.guild.roles, name="Premium",
            )
            set_premium_role(role)
            if role is None:
                logger.warning(
                    "Premium role not found in guild %s",
                    admin_channel.guild.id,
                )
            else:
                logger.info("Cached Premium role: %s", role)
        else:
            logger.warning(
                "Could not resolve admin channel %s; Premium role not cached.",
                ADMIN_CHANNEL_ID,
            )
    else:
        logger.warning(
            "ADMIN_CHANNEL_ID not set; Premium role not cached."
        )

    # Start the webhook server as a background task on the bot loop.
    bot.loop.create_task(_start_webhook_server(bot))