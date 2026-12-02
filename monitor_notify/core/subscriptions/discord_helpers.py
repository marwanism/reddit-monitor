"""Discord-side helpers for the subscriptions module.

Two responsibilities:

  - Resolve a Discord member and the Premium role, applying the role
    when Stripe reports a successful payment and removing it when
    Stripe reports a cancellation.
  - Find or create the user's subscription thread so a confirmation
    message can be posted there.

The thread notification path used to build a fake Interaction object
just to reuse `get_or_create_user_thread`. That hack is gone; the
notification helper now looks the thread up directly.
"""
from __future__ import annotations

import logging
from typing import Optional

import discord

from .config import ADMIN_CHANNEL_ID, SUBSCRIPTION_CHANNEL_ID
from .state import get_premium_role, set_premium_role

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Channel checks
# ---------------------------------------------------------------------------

def subs_channel_only(interaction: discord.Interaction) -> bool:
    """Command check for the subscription channel.

    Returns True when SUBSCRIPTION_CHANNEL_ID is not configured, which
    lets the command run anywhere. Otherwise the command only works in
    the configured channel.
    """
    if not SUBSCRIPTION_CHANNEL_ID:
        return True
    return str(interaction.channel_id) == SUBSCRIPTION_CHANNEL_ID


# ---------------------------------------------------------------------------
# Thread management
# ---------------------------------------------------------------------------

async def get_or_create_user_thread(
    interaction: discord.Interaction,
    thread_name: str,
) -> discord.Thread:
    """Return the user's active subscription thread, creating one if needed.

    Prefers an active thread with the given name; falls back to
    unarchiving an archived one; creates a new private thread as a last
    resort.
    """
    thread = discord.utils.get(interaction.channel.threads, name=thread_name)
    if thread:
        return thread

    async for archived in interaction.channel.archived_threads(private=True, limit=25):
        if archived.name == thread_name:
            await archived.edit(archived=False)
            return archived

    thread = await interaction.channel.create_thread(
        name=thread_name,
        type=discord.ChannelType.private_thread,
    )
    await thread.add_user(interaction.user)
    logger.info(
        "Created private subscription thread %s for user %s",
        thread_name, interaction.user.id,
    )
    return thread


async def _notify_subscription_thread(
    bot: discord.Client,
    member: discord.Member,
    message: str,
) -> None:
    """Post a message in the member's subscription thread if it exists.

    Silently no-ops if the thread cannot be found, so a missing thread
    never blocks a role change.
    """
    if not ADMIN_CHANNEL_ID:
        return

    admin_channel = bot.get_channel(int(ADMIN_CHANNEL_ID))
    if admin_channel is None:
        return

    thread_name = f"subscription-{member.id}"
    thread = discord.utils.get(admin_channel.threads, name=thread_name)

    if thread is None:
        try:
            async for archived in admin_channel.archived_threads(private=True, limit=25):
                if archived.name == thread_name:
                    thread = archived
                    break
        except discord.Forbidden:
            pass

    if thread is None:
        return

    try:
        await thread.send(message)
    except (discord.Forbidden, discord.HTTPException):
        logger.warning(
            "Could not notify subscription thread for user %s", member.id,
        )


# ---------------------------------------------------------------------------
# Role resolution
# ---------------------------------------------------------------------------

async def _resolve_guild_member(
    bot: discord.Client, user_id: int,
) -> Optional[discord.Member]:
    """Return the member object for a user id, or None.

    Tries the cache first, then fetches. Returns None on NotFound so
    callers can distinguish "user does not exist" from a transient API
    failure (which raises).
    """
    if not ADMIN_CHANNEL_ID:
        return None

    admin_channel = bot.get_channel(int(ADMIN_CHANNEL_ID))
    if admin_channel is None:
        return None

    guild = admin_channel.guild
    member = guild.get_member(user_id)
    if member is not None:
        return member

    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound:
        return None


def _resolve_premium_role(guild: discord.Guild) -> Optional[discord.Role]:
    """Return the Premium role, caching it in module state."""
    role = get_premium_role() or discord.utils.get(guild.roles, name="Premium")
    if role is not None:
        set_premium_role(role)
    return role


# ---------------------------------------------------------------------------
# Public role operations
# ---------------------------------------------------------------------------

async def assign_premium_role(bot: discord.Client, discord_user_id: str) -> None:
    """Grant the Premium role to a user. Called from the webhook."""
    try:
        user_id = int(discord_user_id)
    except (TypeError, ValueError):
        return

    member = await _resolve_guild_member(bot, user_id)
    if member is None:
        return

    role = _resolve_premium_role(member.guild)
    if role is None:
        logger.warning("Premium role not found on guild %s", member.guild.id)
        return

    if role in member.roles:
        # Renewal: the role is already present.
        try:
            await member.send("Subscription renewed!")
        except discord.Forbidden:
            pass
        return

    try:
        await member.add_roles(role, reason="Stripe payment succeeded")
    except discord.Forbidden:
        logger.warning(
            "Forbidden while assigning Premium role to user %s", user_id,
        )
        return

    logger.info("Assigned Premium role to user %s via Stripe webhook", user_id)
    await _notify_subscription_thread(
        bot, member,
        f"{member.mention}, your Premium role has been assigned! "
        "Thanks for subscribing.",
    )


async def remove_premium_role(bot: discord.Client, discord_user_id: str) -> None:
    """Remove the Premium role from a user. Called from the webhook."""
    try:
        user_id = int(discord_user_id)
    except (TypeError, ValueError):
        return

    member = await _resolve_guild_member(bot, user_id)
    if member is None:
        return

    role = _resolve_premium_role(member.guild)
    if role is None:
        return

    if role not in member.roles:
        return

    try:
        await member.remove_roles(role, reason="Stripe subscription ended")
    except discord.Forbidden:
        logger.warning(
            "Forbidden while removing Premium role from user %s", user_id,
        )
        return

    logger.info("Removed Premium role from user %s", user_id)
    try:
        await member.send(
            "Your Premium subscription has ended. The role has been removed."
        )
    except discord.Forbidden:
        logger.warning(
            "Forbidden while notifying user %s about role removal", user_id,
        )