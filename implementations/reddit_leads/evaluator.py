from monitor_notify.core.interfaces.evaluator import BaseEvaluator, EvaluationResult


class RedditIngestEvaluator(BaseEvaluator):
    source_key = "reddit_ingest"

    def evaluate(self, watch, previous, current):
        return EvaluationResult(notify=False)
