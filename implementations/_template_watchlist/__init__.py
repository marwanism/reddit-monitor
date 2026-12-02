"""Reference implementation: watchlist mode against Hacker News.

Watches specific Hacker News story IDs and notifies when their score
crosses a per-watch threshold. Demonstrates:

  - an adapter with both `fetch` (item lookup) and `search` (HN Algolia)
  - an evaluator that compares previous and current observations
  - a discovery module with a config modal (the score threshold)

The source (Hacker News) has no WAF, no session requirements, and low
rate limits, so the adapter uses urllib from the standard library
rather than the shared browser. An adapter that talks to a protected
source would use `session_manager.request_get` or `fetch_from_page`
instead.

Copy this directory to implementations/<your-name>/ and replace the
adapter, evaluator, and discovery pieces with your source's logic.
"""

from .adapter import HackerNewsAdapter
from .config import NOTIFY_CHANNEL_ID, SOURCE_KEY, START_URL
from .discovery import build_discovery
from .evaluator import ScoreThresholdEvaluator

from monitor_notify.core.browser.session_manager import SourceProfile


def build_sources() -> list[SourceProfile]:
    return [SourceProfile(
        key=SOURCE_KEY,
        start_url=START_URL,
        display_name="Hacker News",
    )]


def build_adapters(session_manager):
    return {SOURCE_KEY: HackerNewsAdapter(session_manager)}


def build_evaluators():
    return {SOURCE_KEY: ScoreThresholdEvaluator()}


def build_discovery_modules(*, database, adapters):
    return build_discovery(
        database=database,
        adapter=adapters[SOURCE_KEY],
        notify_channel_id=NOTIFY_CHANNEL_ID,
    )