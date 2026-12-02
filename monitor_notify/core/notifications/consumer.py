"""Notification consumer.

Claims a batch of undelivered notifications, delivers each via the
configured notifier, and marks them delivered (or releases the claim
on failure). The consumer does not know what a notification is for; it
only knows how to claim, deliver, and mark.

Concurrency and crash safety:

- `claim_batch` on the repository is atomic. Two consumers running
  concurrently (rolling redeploy of the Discord container) do not
  claim the same rows.
- A claim that is not marked delivered or released within the claim
  timeout becomes claimable again by another consumer. This covers a
  crash between claim and deliver.
- A delivery failure releases the claim immediately so the next
  iteration retries instead of waiting out the timeout.
- The stated preference across the project is "double delivery is
  preferable to a missed notification". If a crash occurs after
  Discord accepted the send but before mark_delivered committed, the
  notification will be delivered again on the next iteration. That is
  the intended tradeoff.

Threading:

- The repository and notifier are called from the same asyncio task.
  Repository methods are synchronous and thread-safe; the consumer
  wraps them in `asyncio.to_thread` so a slow database call does not
  block the event loop.
"""
from __future__ import annotations

import asyncio
import functools
import logging
from typing import Optional

from ..interfaces.notifier import BaseNotifier
from ..persistence.base import NotificationRepository

logger = logging.getLogger(__name__)


class NotificationConsumer:
    """Claims and delivers notification batches."""

    def __init__(
        self,
        *,
        repository: NotificationRepository,
        notifier: BaseNotifier,
        consumer_id: str,
        batch_size: int = 25,
        claim_timeout_seconds: float = 60.0,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        if claim_timeout_seconds <= 0:
            raise ValueError("claim_timeout_seconds must be > 0")

        self._repo = repository
        self._notifier = notifier
        self._consumer_id = consumer_id
        self._batch_size = batch_size
        self._claim_timeout = claim_timeout_seconds

    @property
    def consumer_id(self) -> str:
        return self._consumer_id

    # ------------------------------------------------------------------
    # One iteration
    # ------------------------------------------------------------------

    async def run_once(self) -> int:
        """Claim a batch, deliver, mark or release. Returns the number
        of notifications successfully delivered this iteration.

        Never raises: any error during claim is logged and treated as
        zero, and errors during a single delivery fail that notification
        without affecting the rest of the batch.
        """
        try:
            claimed = await asyncio.to_thread(
                functools.partial(
                    self._repo.claim_batch,
                    consumer_id=self._consumer_id,
                    limit=self._batch_size,
                    timeout_seconds=self._claim_timeout,
                )
            )
        except Exception:
            logger.exception("Notification claim failed.")
            return 0

        if not claimed:
            logger.debug(
                "Consumer %s: no notifications claimed.", self._consumer_id,
            )
            return 0

        logger.info(
            "Consumer %s claimed %d notification(s).",
            self._consumer_id, len(claimed),
        )

        delivered = 0
        for notification in claimed:
            ok = await self._deliver_one(notification)
            if not ok:
                await self._release(notification.id)
                continue

            if await self._mark_delivered(notification.id):
                delivered += 1
                logger.info(
                    "Delivered notification %s (watch=%s, channel=%s).",
                    notification.id,
                    notification.watch_id,
                    notification.channel_id,
                )

        return delivered

    # ------------------------------------------------------------------
    # Per-notification helpers
    # ------------------------------------------------------------------

    async def _deliver_one(self, notification) -> bool:
        """Call the notifier. Returns True only if the notifier says so.

        A raise from the notifier is treated as a False return so the
        claim is released and the notification retries. This keeps a
        buggy notifier from wedging the whole consumer.
        """
        try:
            return await self._notifier.deliver(notification)
        except Exception:
            logger.exception(
                "Notifier raised for notification %s.", notification.id,
            )
            return False

    async def _mark_delivered(self, notification_id: int) -> bool:
        try:
            return await asyncio.to_thread(
                self._repo.mark_delivered, notification_id,
            )
        except Exception:
            logger.exception(
                "Failed to mark notification %s delivered.", notification_id,
            )
            return False

    async def _release(self, notification_id: int) -> None:
        try:
            await asyncio.to_thread(
                self._repo.release_claim,
                notification_id,
                self._consumer_id,
            )
        except Exception:
            logger.exception(
                "Failed to release claim for notification %s.", notification_id,
            )