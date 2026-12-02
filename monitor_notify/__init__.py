"""monitor-notify-skeleton: a reusable monitor-and-notify framework.

The framework owns the polling loop, browser identity, database
coordination, multi-container lease, health reporting, log aggregation,
and Discord command scaffolding. An implementation provides two files:
an adapter (what to fetch) and an evaluator (what counts as a
notification).
"""

__version__ = "0.1.0"