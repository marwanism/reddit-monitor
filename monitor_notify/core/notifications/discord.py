"""Discord notifier.

Delivers a payload (built by payload.build_discord_payload) as a
Discord embed. The notifier is bound to a bot after construction,
which lets a caller create the notifier before the bot exists and
hand it to the polling engine at the same time as the consumer.

Only the Discord container actually calls `deliver`. In the monitor
role, `PayloadOnlyNotifier` is used instead; it produces identical
payloads but raises on delivery.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

import discord

from ..interfaces.notifier import BaseNotifier
from ..models import Notification, Observation, Watch
from .payload import DEFAULT_COLOR, MAX_FIELDS, build_discord_payload

logger = logging.getLogger(__name__)


async def _resolve_channel(
    bot: discord.Client, channel_id: str,
) -> Optional[discord.abc.Messageable]:
    try:
        channel = bot.get_channel(int(channel_id))
        if channel is not None:
            return channel
        return await bot.fetch_channel(int(channel_id))
    except (ValueError, discord.NotFound, discord.Forbidden, discord.HTTPException):
        logger.exception("Unable to resolve Discord channel %s", channel_id)
        return None


class DiscordNotifier(BaseNotifier):
    """Delivers notifications as Discord embeds."""

    def __init__(self, bot: Optional[discord.Client] = None) -> None:
        self._bot = bot

    def bind(self, bot: discord.Client) -> None:
        """Attach a bot after construction. Called by create_bot."""
        self._bot = bot

    # ------------------------------------------------------------------
    # Payload construction
    # ------------------------------------------------------------------

    def build_payload(
        self,
        watch: Watch,
        observation: Observation,
        reason: Optional[str],
    ) -> dict[str, Any]:
        return build_discord_payload(watch, observation, reason)

    # ------------------------------------------------------------------
    # Delivery
    # ------------------------------------------------------------------

    async def deliver(self, notification: Notification) -> bool:
        if self._bot is None:
            logger.error(
                "DiscordNotifier has no bot bound; cannot deliver "
                "notification %s.", notification.id,
            )
            return False

        channel_id = notification.channel_id
        if not channel_id:
            logger.error(
                "Notification %s has no channel_id; cannot deliver.",
                notification.id,
            )
            return False

        channel = await _resolve_channel(self._bot, channel_id)
        if channel is None:
            return False

        embed = self._build_embed(notification.payload)

        try:
            await channel.send(embed=embed)
            return True
        except (discord.Forbidden, discord.HTTPException):
            logger.exception(
                "Failed to send notification %s to channel %s",
                notification.id, channel_id,
            )
            return False

    # ------------------------------------------------------------------
    # Embed construction
    # ------------------------------------------------------------------

    @staticmethod
    def _build_embed(payload: dict[str, Any]) -> discord.Embed:
        embed = discord.Embed(
            title=payload.get("title") or "Notification",
            description=payload.get("description") or None,
            url=payload.get("url") or None,
            color=int(payload.get("color") or DEFAULT_COLOR),
            timestamp=discord.utils.utcnow(),
        )

        image_url = payload.get("image_url")
        if image_url:
            embed.set_thumbnail(url=image_url)

        for field in (payload.get("fields") or [])[:MAX_FIELDS]:
            name = field.get("name")
            value = field.get("value")
            if not name or not value:
                continue
            embed.add_field(
                name=str(name)[:256],
                value=str(value),
                inline=bool(field.get("inline", True)),
            )

        footer = payload.get("footer")
        if footer:
            embed.set_footer(text=str(footer)[:2048])

        return embed