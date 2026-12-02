"""The polling engine.

The engine's cycle, in one sentence: load active watches, group them by
source, and for each source whose lease is held (or that needs no
lease), fetch its watches via the adapter, run the evaluator on each
observation, enqueue any resulting notifications, and persist the
latest observation plus adapter state.

Everything the engine needs is injected at construction: the database,
the session manager, the adapters, the evaluators, the notifier, and
(optionally) lease managers.
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Iterable, Optional

from ..browser.session_manager import BrowserSessionManager
from ..exceptions import (
    AdapterError,
    EvaluatorError,
    SourceBlockedError,
    SourceUnavailableError,
)
from ..interfaces.adapter import BaseAdapter
from ..interfaces.evaluator import BaseEvaluator
from ..interfaces.notifier import BaseNotifier
from ..models import Observation, Watch
from ..persistence.base import Database
from .lease import LeaseManager

logger = logging.getLogger(__name__)


@dataclass
class PollingRoundSummary:
    started_at: float
    elapsed_seconds: float
    sources_seen: int
    sources_polled: int
    sources_skipped_lease: int
    sources_skipped_no_adapter: int
    watches_attempted: int
    observations: int
    notifications_queued: int
    errors: int

    def as_log_line(self) -> str:
        return (
            f"Polling cycle completed in {self.elapsed_seconds:.2f}s: "
            f"sources_polled={self.sources_polled} "
            f"watches_attempted={self.watches_attempted} "
            f"observations={self.observations} "
            f"notifications_queued={self.notifications_queued} "
            f"skipped_lease={self.sources_skipped_lease} "
            f"skipped_no_adapter={self.sources_skipped_no_adapter} "
            f"errors={self.errors}"
        )


class PollingEngine:
    """Runs one round per `poll_once()` call."""

    def __init__(
        self,
        *,
        database: Database,
        session_manager: BrowserSessionManager,
        adapters: dict[str, BaseAdapter],
        evaluators: dict[str, BaseEvaluator],
        notifier: BaseNotifier,
        lease_managers: Optional[dict[str, LeaseManager]] = None,
        max_source_workers: int = 4,
    ) -> None:
        if not adapters:
            raise ValueError("PollingEngine requires at least one adapter")

        self._db = database
        self._session = session_manager
        self._adapters = dict(adapters)
        self._evaluators = dict(evaluators)
        self._notifier = notifier
        self._leases = dict(lease_managers or {})
        self._max_workers = max(1, int(max_source_workers))

        # Sanity: every adapter must have an evaluator and vice versa.
        missing_eval = set(self._adapters) - set(self._evaluators)
        if missing_eval:
            raise ValueError(
                f"Missing evaluators for sources: {sorted(missing_eval)}"
            )

    # ------------------------------------------------------------------
    # One round
    # ------------------------------------------------------------------

    def poll_once(self) -> PollingRoundSummary:
        started = time.monotonic()

        watches = self._db.watches.list_active()
        grouped = self._group_by_source(watches)

        summary = PollingRoundSummary(
            started_at=started,
            elapsed_seconds=0.0,
            sources_seen=len(grouped),
            sources_polled=0,
            sources_skipped_lease=0,
            sources_skipped_no_adapter=0,
            watches_attempted=0,
            observations=0,
            notifications_queued=0,
            errors=0,
        )

        runnable: list[tuple[str, list[Watch]]] = []
        for source_key, source_watches in grouped.items():
            if source_key not in self._adapters:
                summary.sources_skipped_no_adapter += 1
                logger.warning(
                    "Source %s has %d active watch(es) but no adapter in "
                    "this container; skipping.",
                    source_key, len(source_watches),
                )
                continue
            lease = self._leases.get(source_key)
            if lease is not None and not lease.holds_lease:
                summary.sources_skipped_lease += 1
                continue
            runnable.append((source_key, source_watches))

        if not runnable:
            summary.elapsed_seconds = time.monotonic() - started
            logger.info(summary.as_log_line())
            return summary

        worker_count = min(self._max_workers, len(runnable))
        if worker_count <= 1:
            for source_key, source_watches in runnable:
                self._process_source(source_key, source_watches, summary)
        else:
            with ThreadPoolExecutor(
                max_workers=worker_count,
                thread_name_prefix="polling-source",
            ) as executor:
                futures = {
                    executor.submit(
                        self._process_source, source_key, source_watches, summary,
                    ): source_key
                    for source_key, source_watches in runnable
                }
                for future in as_completed(futures):
                    source_key = futures[future]
                    try:
                        future.result()
                    except Exception:
                        logger.exception(
                            "Unhandled error while polling source %s", source_key,
                        )
                        summary.errors += 1

        summary.elapsed_seconds = time.monotonic() - started
        logger.info(summary.as_log_line())
        return summary

    # ------------------------------------------------------------------
    # Source processing
    # ------------------------------------------------------------------

    def _process_source(
        self,
        source_key: str,
        watches: list[Watch],
        summary: PollingRoundSummary,
    ) -> None:
        summary.sources_polled += 1

        adapter = self._adapters[source_key]
        evaluator = self._evaluators[source_key]

        # Fetch the whole source in one call. An implementation can
        # override fetch_many to batch (Target's multi-TCIN summary,
        # GraphQL multi-node queries, etc.).
        try:
            results = adapter.fetch_many(watches)
        except SourceBlockedError as exc:
            logger.warning(
                "Source %s is blocked (%s); releasing lease if held.",
                source_key, exc,
            )
            self._release_lease(source_key, reason="source_blocked")
            summary.errors += 1
            return
        except SourceUnavailableError as exc:
            logger.warning("Source %s unavailable: %s", source_key, exc)
            summary.errors += 1
            return
        except AdapterError as exc:
            logger.warning("Adapter error for source %s: %s", source_key, exc)
            summary.errors += 1
            return
        except Exception:
            logger.exception(
                "Unhandled adapter failure for source %s", source_key,
            )
            summary.errors += 1
            return

        for watch in watches:
            if watch.id is None:
                continue
            summary.watches_attempted += 1

            observations = results.get(watch.id)
            if observations is None:
                continue

            try:
                last_observation = self._process_watch(
                    watch, observations, evaluator, summary,
                )
            except EvaluatorError as exc:
                logger.warning(
                    "Evaluator error for watch %s: %s", watch.id, exc,
                )
                summary.errors += 1
                continue
            except Exception:
                logger.exception(
                    "Unhandled error processing watch %s", watch.id,
                )
                summary.errors += 1
                continue

            # Persist even if there were no observations only if the
            # adapter updated internal_state (a stream cursor can move
            # forward without any single observation being new).
            if last_observation is not None or watch.internal_state:
                try:
                    self._db.watches.update_observation(
                        watch.id, last_observation, watch.internal_state,
                    )
                except Exception:
                    logger.exception(
                        "Failed to persist observation for watch %s", watch.id,
                    )
                    summary.errors += 1

        # After the round, if the source has gone blocked, release the
        # lease so a peer can take over. This is checked after the
        # adapter has had a chance to raise SourceBlockedError, and also
        # covers the case where the block status was recorded without
        # an exception (session_manager marked it cold).
        if self._source_is_blocked(source_key):
            self._release_lease(source_key, reason="source_blocked_post_round")

    def _process_watch(
        self,
        watch: Watch,
        observations: Iterable[Observation],
        evaluator: BaseEvaluator,
        summary: PollingRoundSummary,
    ) -> Optional[Observation]:
        """Consume an observation stream, evaluate each item, enqueue
        notifications, and return the last observation (or None if the
        stream was empty)."""
        last: Optional[Observation] = None
        previous = watch.last_observation

        for observation in observations:
            summary.observations += 1

            try:
                result = evaluator.evaluate(watch, previous, observation)
            except EvaluatorError:
                raise
            except Exception as exc:
                raise EvaluatorError(str(exc)) from exc

            if result.notify:
                payload = self._notifier.build_payload(
                    watch, observation, result.reason,
                )
                try:
                    self._db.notifications.enqueue(
                        watch_id=watch.id,  # type: ignore[arg-type]
                        channel_id=watch.notify_channel_id,
                        payload=payload,
                    )
                    summary.notifications_queued += 1
                except Exception:
                    logger.exception(
                        "Failed to enqueue notification for watch %s", watch.id,
                    )
                    summary.errors += 1

            # The framework keeps only the latest observation. Each new
            # observation replaces the previous one for the evaluator's
            # next cycle. For stream mode with multiple items, this means
            # the evaluator sees the last item of the batch as "previous"
            # next cycle, which is the intended semantics.
            previous = observation
            last = observation

        return last

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _group_by_source(watches: Iterable[Watch]) -> dict[str, list[Watch]]:
        grouped: dict[str, list[Watch]] = {}
        for watch in watches:
            grouped.setdefault(watch.source_key, []).append(watch)
        return grouped

    def _source_is_blocked(self, source_key: str) -> bool:
        try:
            health = self._session.browser_health_snapshot()
        except Exception:
            return False
        return source_key in health.get("captcha_blocked_sources", [])

    def _release_lease(self, source_key: str, *, reason: str) -> None:
        lease = self._leases.get(source_key)
        if lease is None or not lease.holds_lease:
            return
        try:
            lease.release(reason=reason)
        except Exception:
            logger.exception(
                "Failed to release lease for %s (reason=%s)",
                source_key, reason,
            )