"""Process-local state for the subscriptions module.

Two values are shared across the command handlers, the webhook
handlers, and the role-assignment helpers:

  - `stripe_customer_cache`: a Discord user id -> Stripe customer id
    map. Avoids a Stripe search on every command invocation.

  - `premium_role`: a cached `discord.Role` object, resolved once in
    `on_ready` from the admin channel's guild. Read on every role
    assignment to avoid a `discord.utils.get` call on the guild's
    roles list.

Both are guarded by a lock because the webhook handler runs on the
aiohttp event loop thread, while the role caching happens on the
Discord client loop; in practice both are the same loop, but the lock
documents the intent and prevents surprises if the module is ever
moved to a thread pool.
"""
from __future__ import annotations

import threading
from typing import Dict, Optional

import discord

_lock = threading.RLock()
_stripe_customer_cache: Dict[int, str] = {}
_premium_role: Optional[discord.Role] = None


def get_cached_customer_id(discord_user_id: int) -> Optional[str]:
    with _lock:
        return _stripe_customer_cache.get(discord_user_id)


def set_cached_customer_id(discord_user_id: int, customer_id: str) -> None:
    with _lock:
        _stripe_customer_cache[discord_user_id] = customer_id


def get_premium_role() -> Optional[discord.Role]:
    with _lock:
        return _premium_role


def set_premium_role(role: Optional[discord.Role]) -> None:
    global _premium_role
    with _lock:
        _premium_role = role