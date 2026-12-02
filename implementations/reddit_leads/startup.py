from __future__ import annotations

import logging

from .repository import RedditRepository


logger = logging.getLogger(__name__)


def apply_first_run_rule(repository: RedditRepository) -> bool:
    if repository.count_by_status() and sum(repository.count_by_status().values()) > 0:
        return False
    repository.bump_epoch()
    logger.info("Fresh database detected; bumped feed epoch for backfill.")
    return True
