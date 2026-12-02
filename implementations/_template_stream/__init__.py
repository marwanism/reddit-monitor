"""Reference implementation: stream mode against Hacker News.

Polls the HN new-stories list and notifies when a new story's title
matches any of a watch's configured keywords. Demonstrates:

  - an adapter that uses internal_state as a cursor (last seen story id)
  - an evaluator that sees previous=None for every new item
  - a stream discovery module with /create, /list, /delete

The evaluator in this template is keyword matching, but the same shape
supports any criterion: an LLM reading the post body, a regex, a
scoring function. Whatever the criterion, it takes the observation and
returns EvaluationResult(notify=True/False).
"""

from .adapter import HackerNewsStreamAdapter
from .config import NOTIFY_CHANNEL_ID, SOURCE_KEY, START_URL
from .discovery import build_discovery
from .evaluator import KeywordMatchEvaluator

from monitor_notify.core.browser.session_manager import SourceProfile


def build_sources() -> list[SourceProfile]:
    return [SourceProfile(
        key=SOURCE_KEY,
        start_url=START_URL,
        display_name="Hacker News (stream)",
    )]


def build_adapters(session_manager):
    return {SOURCE_KEY: HackerNewsStreamAdapter(session_manager)}


def build_evaluators():
    return {SOURCE_KEY: KeywordMatchEvaluator()}


def build_discovery_modules(*, database, adapters):
    return build_discovery(
        database=database,
        adapter=adapters[SOURCE_KEY],
        notify_channel_id=NOTIFY_CHANNEL_ID,
    )