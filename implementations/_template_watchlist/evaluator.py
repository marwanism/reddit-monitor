"""Score-threshold evaluator.

Notifies when a story's score crosses the per-watch threshold. The
threshold is read from `watch.watch_config["min_score"]`; the discovery
module asks for it during watch creation.

This is the canonical watchlist pattern: compare previous and current,
fire on the transition. The evaluator is stateless; every value it
needs is either in the watch config or in the two observations.
"""
from __future__ import annotations

from typing import Optional

from monitor_notify.core.interfaces.evaluator import (
    BaseEvaluator,
    EvaluationResult,
)
from monitor_notify.core.models import Observation, Watch

from .config import DEFAULT_MIN_SCORE, SOURCE_KEY


class ScoreThresholdEvaluator(BaseEvaluator):
    source_key = SOURCE_KEY

    def evaluate(
        self,
        watch: Watch,
        previous: Optional[Observation],
        current: Observation,
    ) -> EvaluationResult:
        threshold = int(watch.watch_config.get("min_score", DEFAULT_MIN_SCORE))
        current_score = int(current.item.data.get("score") or 0)
        previous_score = (
            int(previous.item.data.get("score") or 0) if previous else 0
        )

        if current_score >= threshold and previous_score < threshold:
            return EvaluationResult(
                notify=True,
                reason=f"Score reached {current_score} (threshold {threshold})",
            )
        return EvaluationResult(notify=False)