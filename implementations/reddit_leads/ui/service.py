from __future__ import annotations

from typing import Any


class PostWorkflowService:
    def __init__(self, repository, channels: dict[str, Any], rating: Any = None):
        self.repository = repository
        self.channels = channels
        self.rating = rating

    def responded(self, reddit_id: str) -> bool:
        result = self.repository.mark_responded(reddit_id)
        return result.ok

    def done(self, reddit_id: str) -> bool:
        result = self.repository.mark_done(reddit_id)
        return result.ok

    def dismiss(self, reddit_id: str) -> bool:
        result = self.repository.dismiss(reddit_id)
        return result.ok
