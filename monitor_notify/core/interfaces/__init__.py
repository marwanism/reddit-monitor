"""Abstract base classes for implementations.

An implementation subclasses these and registers the subclasses with
the framework. The framework never instantiates them directly; it looks
them up from the implementation package's registry.
"""

from .adapter import BaseAdapter
from .discovery import BaseDiscovery, SearchResult
from .evaluator import BaseEvaluator, EvaluationResult
from .notifier import BaseNotifier

__all__ = [
    "BaseAdapter",
    "BaseDiscovery",
    "BaseEvaluator",
    "BaseNotifier",
    "EvaluationResult",
    "SearchResult",
]