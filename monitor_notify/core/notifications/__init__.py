"""Notification delivery pipeline.

Three pieces:

  * `build_discord_payload` — the canonical payload shape, shared by
    every notifier so the monitor and discord roles agree on what a
    queue entry looks like.

  * `DiscordNotifier` — builds and delivers payloads as Discord embeds.
    Used by the discord and combined roles.

  * `PayloadOnlyNotifier` — builds payloads but refuses to deliver.
    Used by the monitor role.

  * `NotificationConsumer` — claims and delivers a batch from the
    queue. Used by the discord and combined roles.
"""

from .consumer import NotificationConsumer
from .discord import DiscordNotifier
from .payload import build_discord_payload
from .payload_only import PayloadOnlyNotifier

__all__ = [
    "DiscordNotifier",
    "NotificationConsumer",
    "PayloadOnlyNotifier",
    "build_discord_payload",
]