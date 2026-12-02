"""Subscription slash commands.

Two commands, button-based:

  /subscribe    — opens a private thread with three options: auto-renewal,
                  one month, or cancel. The first two create a Stripe
                  Checkout session and post the payment link in the thread.
  /unsubscribe  — opens a private thread with a confirm/abort prompt.
                  Confirming cancels the user's active subscription at
                  the end of the current billing period.

The button views validate the acting user via `interaction_check` and
disable themselves after a click. Stripe SDK calls run in a worker
thread via `asyncio.to_thread` so the Discord event loop is not blocked
while Stripe responds.

The `/subscribe` command is restricted to the subscription channel via
`subs_channel_only` when that channel is configured.
"""
from __future__ import annotations

import asyncio
import logging
import time

import discord
from discord import app_commands

from .config import STRIPE_RECURRING_PRICE_ID, DISCORD_INVITE_URL
from .discord_helpers import get_or_create_user_thread, subs_channel_only
from .stripe_helpers import (
    cancel_stripe_subscriptions,
    create_checkout_session,
    find_stripe_customer_id,
    get_or_create_stripe_customer,
    sub_price,
)
from .state import get_premium_role

logger = logging.getLogger(__name__)

ONE_MONTH_SECONDS = 30 * 24 * 60 * 60


# ---------------------------------------------------------------------------
# Checkout
# ---------------------------------------------------------------------------

class SubscriptionChoiceView(discord.ui.View):
    """Auto-renewal / one month / cancel buttons for /subscribe."""

    def __init__(self, *, user_id: int) -> None:
        super().__init__(timeout=300)
        self.user_id = user_id
        self.resolved = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This prompt was opened by another user.", ephemeral=True,
            )
            return False
        if self.resolved:
            await interaction.response.send_message(
                "This prompt has already been used. Run /subscribe again "
                "to start over.",
                ephemeral=True,
            )
            return False
        return True

    def _disable_all(self) -> None:
        self.resolved = True
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(
        label="Auto-renewal", style=discord.ButtonStyle.success, emoji="🔁",
    )
    async def auto_renewal(
        self, interaction: discord.Interaction, button: discord.ui.Button,
    ) -> None:
        await self._start_checkout(interaction, cancel_at=None)

    @discord.ui.button(
        label="One month", style=discord.ButtonStyle.primary, emoji="🕒",
    )
    async def one_month(
        self, interaction: discord.Interaction, button: discord.ui.Button,
    ) -> None:
        cancel_at = int(time.time()) + ONE_MONTH_SECONDS
        await self._start_checkout(interaction, cancel_at=cancel_at)

    @discord.ui.button(
        label="Cancel", style=discord.ButtonStyle.danger, emoji="❌",
    )
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button,
    ) -> None:
        self._disable_all()
        logger.info("User %s cancelled subscription prompt", self.user_id)
        await interaction.response.edit_message(
            content="❌ Subscription process cancelled by user.",
            view=self,
        )

    async def _start_checkout(
        self,
        interaction: discord.Interaction,
        *,
        cancel_at: int | None,
    ) -> None:
        if not STRIPE_RECURRING_PRICE_ID or not DISCORD_INVITE_URL:
            await interaction.response.send_message(
                "Subscription flow is not configured. Please contact an admin.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        try:
            session = await asyncio.to_thread(
                create_checkout_session,
                self.user_id,
                price_id=STRIPE_RECURRING_PRICE_ID,
                cancel_at=cancel_at,
                success_url=DISCORD_INVITE_URL,
                cancel_url=DISCORD_INVITE_URL,
            )
            payment_url = session.url
        except Exception:
            logger.exception(
                "Checkout session creation failed for user %s", self.user_id,
            )
            self._disable_all()
            await interaction.edit_original_response(
                content=(
                    "Failed to create a payment link. Please contact an admin."
                ),
                view=self,
            )
            return

        logger.info("Checkout session created for user %s", self.user_id)
        self._disable_all()
        mode_label = "no auto-renewal" if cancel_at else "auto-renewal"
        await interaction.edit_original_response(
            content=(
                f"**Premium Subscription ({mode_label})**\n"
                f"🔗 Click here to complete your payment: {payment_url}\n"
                "After successful payment, your role will be added automatically."
            ),
            view=self,
        )


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------

class SubscriptionCancellationView(discord.ui.View):
    """Confirm / abort buttons for /unsubscribe."""

    def __init__(self, *, user_id: int) -> None:
        super().__init__(timeout=300)
        self.user_id = user_id
        self.resolved = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This prompt was opened by another user.", ephemeral=True,
            )
            return False
        if self.resolved:
            await interaction.response.send_message(
                "This prompt has already been used.", ephemeral=True,
            )
            return False
        return True

    def _disable_all(self) -> None:
        self.resolved = True
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(
        label="Confirm cancellation",
        style=discord.ButtonStyle.danger,
        emoji="✅",
    )
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button,
    ) -> None:
        await interaction.response.defer()

        try:
            cancelled = await asyncio.to_thread(
                cancel_stripe_subscriptions, self.user_id,
            )
        except Exception:
            logger.exception(
                "Cancellation failed for user %s", self.user_id,
            )
            self._disable_all()
            await interaction.edit_original_response(
                content=(
                    "⚠️ Cancellation failed due to an internal error. "
                    "Please contact an admin."
                ),
                view=self,
            )
            return

        self._disable_all()
        if cancelled == 0:
            logger.warning(
                "No active Stripe subscription found for cancellation "
                "by user %s", self.user_id,
            )
            await interaction.edit_original_response(
                content=(
                    f"{interaction.user.mention}, you don't have an active "
                    "Stripe subscription to cancel. If you think this is a "
                    "mistake, please contact an admin."
                ),
                view=self,
            )
            return

        logger.info(
            "Subscription cancellation requested for user %s", self.user_id,
        )
        await interaction.edit_original_response(
            content=(
                f"🛑 {interaction.user.mention}, your subscription "
                "cancellation has been successfully requested. Your Premium "
                "role will remain active until the end of the current "
                "billing period."
            ),
            view=self,
        )

    @discord.ui.button(
        label="Keep subscription",
        style=discord.ButtonStyle.secondary,
        emoji="❌",
    )
    async def abort(
        self, interaction: discord.Interaction, button: discord.ui.Button,
    ) -> None:
        self._disable_all()
        logger.info("User %s aborted cancellation flow", self.user_id)
        await interaction.response.edit_message(
            content=(
                f"{interaction.user.mention}, subscription cancellation aborted."
            ),
            view=self,
        )


# ---------------------------------------------------------------------------
# Command registration
# ---------------------------------------------------------------------------

def register_subscription_commands(bot: discord.Client) -> None:

    @bot.tree.command(
        name="subscribe",
        description=f"Subscribe to Premium (${sub_price:.2f}/month)",
    )
    @app_commands.check(subs_channel_only)
    async def subscribe(interaction: discord.Interaction) -> None:
        logger.info("Command /subscribe used by %s", interaction.user.id)

        premium_role = get_premium_role()
        if premium_role and premium_role in getattr(interaction.user, "roles", []):
            await interaction.response.send_message(
                f"{interaction.user.mention}, you already have the "
                f"Premium role.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "Opening your private checkout session...", ephemeral=True,
        )

        thread_name = f"subscription-{interaction.user.id}"
        try:
            thread = await get_or_create_user_thread(interaction, thread_name)
        except Exception:
            logger.exception(
                "Failed to open subscription thread for user %s",
                interaction.user.id,
            )
            return

        view = SubscriptionChoiceView(user_id=interaction.user.id)
        prompt_message = await thread.send(
            f"{interaction.user.mention}, choose a subscription option:\n"
            "🔁 **Auto-renewal** — recurring monthly subscription.\n"
            "🕒 **One month** — single month, no auto-renewal.\n"
            "❌ **Cancel** — close this prompt without subscribing.",
            view=view,
        )
        view.message = prompt_message
        logger.info(
            "Sent subscription prompt to thread %s for user %s",
            thread.id, interaction.user.id,
        )

    @bot.tree.command(
        name="unsubscribe",
        description="Cancel your Premium subscription",
    )
    async def unsubscribe(interaction: discord.Interaction) -> None:
        logger.info("Command /unsubscribe used by %s", interaction.user.id)

        if get_premium_role() is None:
            await interaction.response.send_message(
                "The 'Premium' role doesn't exist. Please reach out to an "
                "admin.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        # Look up the customer first. If they have no customer record,
        # they never subscribed; return without creating one.
        try:
            customer_id = await asyncio.to_thread(
                find_stripe_customer_id, interaction.user.id,
            )
        except Exception:
            logger.exception(
                "Failed to look up Stripe customer for user %s",
                interaction.user.id,
            )
            await interaction.followup.send(
                "Could not reach Stripe. Please try again shortly.",
                ephemeral=True,
            )
            return

        if customer_id is None:
            await interaction.followup.send(
                f"{interaction.user.mention}, you don't have an active "
                "subscription to cancel.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            "Opening your private cancellation session...", ephemeral=True,
        )

        thread_name = f"subscription-{interaction.user.id}"
        try:
            thread = await get_or_create_user_thread(interaction, thread_name)
        except Exception:
            logger.exception(
                "Failed to open cancellation thread for user %s",
                interaction.user.id,
            )
            return

        view = SubscriptionCancellationView(user_id=interaction.user.id)
        prompt_message = await thread.send(
            f"{interaction.user.mention}, are you sure you want to cancel "
            "your Premium subscription?\n"
            "✅ **Confirm cancellation** — cancel at the end of the current "
            "billing period.\n"
            "❌ **Keep subscription** — abort this command and stay "
            "subscribed.",
            view=view,
        )
        view.message = prompt_message
        logger.info(
            "Sent cancellation prompt to thread %s for user %s",
            thread.id, interaction.user.id,
        )