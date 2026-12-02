"""Optional premium/Stripe subscriptions module.

Loaded only when `ENABLE_SUBSCRIPTIONS=1`. Provides:

  - `/subscribe` and `/unsubscribe` slash commands with button-based
    confirmation flows (no reactions).
  - A Stripe webhook server, started by the subscription events hook
    during `on_ready`, that grants and revokes the Premium role when
    Stripe reports a successful payment or a cancellation.
  - A private-thread notification helper that pings users after role
    changes.

The framework's `client.py` and `events.py` import this module lazily.
When subscriptions are disabled, none of these files is imported and
the Stripe SDK is never used.
"""

from .commands import register_subscription_commands
from .discord_helpers import (
    assign_premium_role,
    remove_premium_role,
)
from .events import (
    register_subscription_event_handlers,
    register_subscription_events_on_ready,
)

__all__ = [
    "assign_premium_role",
    "register_subscription_commands",
    "register_subscription_event_handlers",
    "register_subscription_events_on_ready",
    "remove_premium_role",
]