from .adapter import RedditIngestAdapter
from .evaluator import RedditIngestEvaluator

from dataclasses import dataclass, field


@dataclass
class SourceProfile:
    key: str
    start_url: str
    display_name: str
    hard_block_statuses: tuple = ()
    waf_block_statuses: tuple = ()


SOURCE_KEY = "reddit_ingest"


def build_sources() -> list[SourceProfile]:
    return [SourceProfile(
        key=SOURCE_KEY,
        start_url="https://www.reddit.com/",
        display_name="Reddit ingest",
        hard_block_statuses=(),
        waf_block_statuses=(),
    )]


def build_adapters(session_manager):
    return {SOURCE_KEY: RedditIngestAdapter(session_manager)}


def build_evaluators():
    return {SOURCE_KEY: RedditIngestEvaluator()}
