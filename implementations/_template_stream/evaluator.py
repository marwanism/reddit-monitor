"""Keyword-match evaluator.

Notifies for any new story whose title contains one of the watch's
configured keywords. The keyword list is read from
`watch.watch_config["keywords"]`; the discovery module sets it at
creation time.

Note the pattern: in stream mode `previous` is None for every new item,
because every item in the stream is new. The evaluator looks only at
`current`. This is the main evaluator difference between watchlist and
stream mode.
"""
from __future__ import annotations

from typing import Optional

from monitor_notify.core.interfaces.evaluator import (
    BaseEvaluator,
    EvaluationResult,
)
from monitor_notify.core.models import Observation, Watch

from .config import DEFAULT_KEYWORDS, SOURCE_KEY


class KeywordMatchEvaluator(BaseEvaluator):
    source_key = SOURCE_KEY

    def evaluate(
        self,
        watch: Watch,
        previous: Optional[Observation],
        current: Observation,
    ) -> EvaluationResult:
        keywords = [
            str(k).strip().lower()
            for k in (watch.watch_config.get("keywords") or DEFAULT_KEYWORDS)
            if str(k).strip()
        ]
        if not keywords:
            return EvaluationResult(notify=False)

        title = (current.item.title or "").lower()
        if not title:
            return EvaluationResult(notify=False)

        matched = [kw for kw in keywords if kw in title]
        if not matched:
            return EvaluationResult(notify=False)

        return EvaluationResult(
            notify=True,
            reason=f"Title matched: {', '.join(matched)}",
        )