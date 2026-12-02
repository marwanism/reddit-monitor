"""Discord event handlers and the alert consumer loop.

The alert consumer loop is defined inside `register_events` so it can
close over `bot`. This is a deliberate choice: discord.ext.tasks does
NOT forward a `tasks.loop`'s `start()` arguments to its `before_loop`
handler, only to the loop body. Closing over `bot` sidesteps the entire
class of "which arguments does this handler actually receive" bugs. In
the sibling PokeTracker project, that bug caused a silent failure where
the loop was scheduled, never ran, and swallowed its own exception. The
done callback below is the permanent safety net against that failure
mode recurring.

Subscriptions are opt-in. When `ENABLE_SUBSCRIPTIONS` is false, the
subscription module is not imported and its events (premium role
caching, webhook startup) do not run.
"""
from __future__ import annotations

import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import tasks

from ..config import ALERT_CONSUMER_INTERVAL_SECONDS, ENABLE_SUBSCRIPTIONS
from ..notifications.consumer import NotificationConsumer

logger = logging.getLogger(__name__)


def register_events(
    bot: discord.Client,
    *,
    consumer: NotificationConsumer,
) -> None:
    """Register the framework's event handlers and the alert consumer.

    `consumer` is constructed by create_bot and closed over here.
    """

    # ------------------------------------------------------------------
    # Alert consumer loop
    # ------------------------------------------------------------------

    @tasks.loop(seconds=ALERT_CONSUMER_INTERVAL_SECONDS)
    async def check_updates() -> None:
        try:
            await consumer.run_once()
        except Exception:
            # run_once already swallows the errors it expects; anything
            # that reaches here is a real bug, log it fully.
            logger.exception("Alert consumer iteration failed.")

    @check_updates.before_loop
    async def before_check_updates() -> None:
        await bot.wait_until_ready()

    def _on_task_done(task: asyncio.Task) -> None:
        """Permanent safety net for the alert consumer task.

        asyncio does not surface unawaited task exceptions; without this
        callback a crash inside the loop would be silent. The callback
        fires exactly once, at shutdown, or on an unexpected crash.
        """
        if task.cancelled():
            logger.info("Alert consumer task was cancelled.")
            return
        exc = task.exception()
        if exc is not None:
            logger.error("Alert consumer task crashed.", exc_info=exc)
            return
        logger.warning(
            "Alert consumer task completed normally (unexpected; the "
            "loop should run for the lifetime of the process)."
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @bot.event
    async def on_ready() -> None:
        logger.info("Logged in as %s", bot.user)

        if ENABLE_SUBSCRIPTIONS:
            try:
                from ..subscriptions.events import (
                    register_subscription_events_on_ready,
                )
                await register_subscription_events_on_ready(bot)
            except Exception:
                logger.exception(
                    "Failed to run subscription startup hooks."
                )

        if not check_updates.is_running():
            check_updates.start()
            task = check_updates.get_task()
            if task is not None:
                task.add_done_callback(_on_task_done)
            logger.info(
                "Alert consumer started (interval=%.2fs, consumer_id=%s).",
                ALERT_CONSUMER_INTERVAL_SECONDS,
                consumer.consumer_id,
            )

        try:
            await bot.tree.sync()
            logger.info("Slash commands synced.")
        except Exception:
            logger.exception("Slash command sync failed.")

    # ------------------------------------------------------------------
    # Error handler
    # ------------------------------------------------------------------

    @bot.tree.error
    async def on_app_command_error(
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        logger.error(
            "Command error for user %s: %s",
            getattr(interaction.user, "id", "unknown"),
            error,
        )

        if isinstance(error, app_commands.errors.MissingPermissions):
            message = (
                "You need the Administrator permission to use this command."
            )
        elif isinstance(error, app_commands.errors.CheckFailure):
            message = "This command is not allowed in this channel."
        else:
            message = f"An error occurred: {error}"

        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception:
            logger.exception("Failed to report command error to user.")

    # ------------------------------------------------------------------
    # Subscriptions: optional additional event handlers
    # ------------------------------------------------------------------

    if ENABLE_SUBSCRIPTIONS:
        try:
            from ..subscriptions.events import (
                register_subscription_event_handlers,
            )
            register_subscription_event_handlers(bot)
        except Exception:
            logger.exception(
                "Failed to register subscription event handlers."
            )