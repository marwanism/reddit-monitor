"""Stream discovery for Hacker News.

Wires the framework's StreamDiscovery with an optional fixed channel.
No config modal is used: the keyword list comes from the /create
command's arguments directly in this template, but the framework's
StreamDiscovery stores them in watch_config at creation.

In practice, extending /create to take a keyword list is a small change
to this module. For the template, we store the default keyword set so
the /create command works without arguments beyond the name.
"""
from __future__ import annotations

import logging
from typing import List, Optional

import discord

from monitor_notify.core.discovery.stream import StreamDiscovery
from monitor_notify.core.interfaces.adapter import BaseAdapter
from monitor_notify.core.persistence.base import Database

from .config import DEFAULT_KEYWORDS, SOURCE_KEY

logger = logging.getLogger(__name__)


def build_discovery(
    *,
    database: Database,
    adapter: BaseAdapter,
    notify_channel_id: Optional[str] = None,
) -> List[StreamDiscovery]:
    if notify_channel_id:
        def _channel_resolver(_interaction: discord.Interaction) -> Optional[str]:
            return notify_channel_id
    else:
        def _channel_resolver(interaction: discord.Interaction) -> Optional[str]:
            channel_id = getattr(interaction, "channel_id", None)
            return str(channel_id) if channel_id else None

    return [StreamDiscovery(
        database=database,
        adapter=adapter,
        source_key=SOURCE_KEY,
        channel_resolver=_channel_resolver,
        command_group=None,
    )]