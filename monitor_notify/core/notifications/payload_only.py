"""Payload-only notifier.

Used by the monitor role. Produces the same Discord-shaped payload as
the Discord notifier so the notification queue is filled with entries
the Discord container can deliver, but does not attempt delivery
itself. This is what allows the polling engine to run in a container
that has no Discord client.
"""
from __future__ import annotations

from typing import Any, Optional

from ..interfaces.notifier import BaseNotifier
from ..models import Notification, Observation, Watch
from .payload import build_discord_payload


class PayloadOnlyNotifier(BaseNotifier):
    """Builds Discord-shaped payloads; refuses to deliver."""

    def build_payload(
        self,
        watch: Watch,
        observation: Observation,
        reason: Optional[str],
    ) -> dict[str, Any]:
        return build_discord_payload(watch, observation, reason)

    async def deliver(self, notification: Notification) -> bool:
        raise RuntimeError(
            "PayloadOnlyNotifier cannot deliver. This instance is only "
            "valid in the monitor role; delivery happens in the Discord "
            "container."
        )