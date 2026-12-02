"""Discord bot: client factory, event handlers, and core commands."""

from .client import BotRuntime, create_bot
from .events import register_events
from .commands_core import register_core_commands

__all__ = [
    "BotRuntime",
    "create_bot",
    "register_core_commands",
    "register_events",
]