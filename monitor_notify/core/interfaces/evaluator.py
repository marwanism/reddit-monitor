"""Evaluator interface.

An evaluator decides, for one observation, whether the framework should
queue a notification. It sees both the previous observation (or None on
first sighting) and the current one, plus the watch's config.

The evaluator is synchronous. Implementations that need async work
(LLM calls, HTTP APIs) can either use a synchronous client or run an
event loop internally; the framework does not care.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from ..models import Observation, Watch


@dataclass(slots=True)
class EvaluationResult:
    """The evaluator's decision for one observation."""

    notify: bool
    #: Optional explanation. The Discord notifier includes this in the
    #: message as a field. Implementations that use an LLM typically put
    #: the model's reasoning here.
    reason: Optional[str] = None
    #: Free-form extras for a custom notifier. The default Discord
    #: notifier ignores this; a custom notifier can use it.
    extra: dict[str, Any] = field(default_factory=dict)


class BaseEvaluator(ABC):
    """Decides whether an observation warrants a notification.

    Subclasses implement ``evaluate``. Evaluators should be stateless;
    any state that must survive across cycles belongs in
    ``watch.internal_state`` (adapter-managed) or ``watch.watch_config``
    (user-set).
    """

    source_key: str = ""

    @abstractmethod
    def evaluate(
        self,
        watch: Watch,
        previous: Optional[Observation],
        current: Observation,
    ) -> EvaluationResult:
        """Return an evaluation for this observation.

        ``previous`` is the watch's ``last_observation`` before this
        cycle, or None if the watch has never been successfully
        observed. Watchlist evaluators typically compare previous and
        current; stream evaluators typically only look at current and
        return ``notify=True`` when a criterion matches.

        Raise EvaluatorError if a decision cannot be made; the
        observation is dropped for this cycle and retried next cycle.
        """
        raise NotImplementedError