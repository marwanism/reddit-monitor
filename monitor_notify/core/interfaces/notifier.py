"""Notifier interface.

A notifier takes a queued Notification and delivers it. The skeleton
ships a Discord notifier; other notifiers (email, Slack, webhook) can be
added by subclassing.

Notifiers are async because delivery targets are typically IO-bound
network services.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional

from ..models import Notification, Observation, Watch


class BaseNotifier(ABC):
    """Delivers notifications to a destination."""

    @abstractmethod
    async def deliver(self, notification: Notification) -> bool:
        """Send the notification. Return True on success, False on
        transient failure. Raising is reserved for permanent failures
        that should not be retried (malformed payload, missing channel)."""
        raise NotImplementedError

    def build_payload(
        self,
        watch: Watch,
        observation: Observation,
        reason: Optional[str],
    ) -> dict[str, Any]:
        """Build a Notification payload from the watch and observation.

        Called by the notification queue writer at the moment the
        evaluator said "notify". The returned dict is stored in the
        Notification row and passed back to ``deliver``.

        The base implementation returns a minimal generic payload. The
        Discord notifier overrides this to produce Discord-embed-shaped
        fields.
        """
        return {
            "title": observation.item.title or watch.name,
            "description": reason or "",
            "url": observation.item.url,
            "image_url": observation.item.image_url,
            "data": observation.item.data,
        }