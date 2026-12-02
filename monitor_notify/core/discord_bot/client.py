"""Discord bot factory.

`create_bot` returns a `BotRuntime` holding the client, the notifier,
and the consumer. Combined mode pulls the notifier out of the runtime
to hand it to the polling engine; the discord role ignores it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import List, Optional, Sequence

import discord
from discord.ext import commands

from ..config import (
    ALERT_CLAIM_TIMEOUT_SECONDS,
    ALERT_CONSUMER_BATCH_SIZE,
    CONTAINER_ID,
    ENABLE_SUBSCRIPTIONS,
)
from ..interfaces.discovery import BaseDiscovery
from ..interfaces.notifier import BaseNotifier
from ..notifications.consumer import NotificationConsumer
from ..notifications.discord import DiscordNotifier
from ..persistence.base import Database
from .commands_core import register_core_commands
from .events import register_events

logger = logging.getLogger(__name__)


@dataclass
class BotRuntime:
    bot: commands.Bot
    notifier: BaseNotifier
    consumer: NotificationConsumer


def create_bot(
    *,
    database: Database,
    discovery_modules: Optional[Sequence[BaseDiscovery]] = None,
    consumer_id: Optional[str] = None,
    notifier: Optional[BaseNotifier] = None,
) -> BotRuntime:
    """Build and configure the Discord client.

    `notifier` is optional; when omitted a `DiscordNotifier` is created
    and bound to the bot inside this function. Callers that want to
    share the notifier with a polling engine (combined role) can create
    it first and pass it in; the notifier is bound to the bot regardless.
    """

    intents = discord.Intents.default()
    intents.message_content = True
    intents.members = True

    bot = commands.Bot(command_prefix="!", intents=intents)

    # ------------------------------------------------------------------
    # Notification pipeline
    # ------------------------------------------------------------------

    if notifier is None:
        notifier = DiscordNotifier()

    if isinstance(notifier, DiscordNotifier):
        notifier.bind(bot)

    consumer = NotificationConsumer(
        repository=database.notifications,
        notifier=notifier,
        consumer_id=consumer_id or CONTAINER_ID,
        batch_size=ALERT_CONSUMER_BATCH_SIZE,
        claim_timeout_seconds=ALERT_CLAIM_TIMEOUT_SECONDS,
    )

    # ------------------------------------------------------------------
    # Events, core commands
    # ------------------------------------------------------------------

    register_events(bot, consumer=consumer)
    register_core_commands(bot)

    # ------------------------------------------------------------------
    # Discovery modules
    # ------------------------------------------------------------------

    registered_discovery: List[str] = []
    for module in (discovery_modules or []):
        try:
            module.register(bot)
            registered_discovery.append(
                getattr(module, "source_key", type(module).__name__)
            )
        except Exception:
            logger.exception(
                "Failed to register discovery module %s.",
                type(module).__name__,
            )

    if registered_discovery:
        logger.info(
            "Registered discovery modules: %s",
            ", ".join(registered_discovery),
        )

    # ------------------------------------------------------------------
    # Subscriptions (opt-in)
    # ------------------------------------------------------------------

    if ENABLE_SUBSCRIPTIONS:
        try:
            from ..subscriptions.commands import (
                register_subscription_commands,
            )
            register_subscription_commands(bot)
            logger.info("Registered subscription commands.")
        except Exception:
            logger.exception("Failed to register subscription commands.")

    return BotRuntime(bot=bot, notifier=notifier, consumer=consumer)