from __future__ import annotations

import re
from typing import Iterable


SUBREDDIT_RE = re.compile(r"^[a-z0-9_]{2,21}$")


class ValidationError(ValueError):
    pass


def validate_feed_input(
    *,
    name: str,
    query: str = "",
    subreddits: str | Iterable[str] = "",
    interval_minutes: int = 15,
    max_age_days: int | None = None,
    feed_count: int = 0,
) -> dict:
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
        raise ValidationError("Feed name must contain between 1 and 60 characters.")
    if not isinstance(query, str):
        raise ValidationError("Query must be text.")
    query = query.strip()
    if len(query) > 200:
        raise ValidationError("Query must be 200 characters or fewer.")

    if isinstance(subreddits, str):
        raw = [part.strip() for part in subreddits.split(",") if part.strip()]
    else:
        raw = [str(part).strip() for part in subreddits if str(part).strip()]

    normalised: list[str] = []
    for item in raw:
        item = item.lower()
        if item.startswith("/r/"):
            item = item[3:]
        elif item.startswith("r/"):
            item = item[2:]
        if not SUBREDDIT_RE.fullmatch(item):
            raise ValidationError(
                f"Subreddit {item!r} is invalid. Use 2 to 21 letters, numbers, or underscores."
            )
        if item not in normalised:
            normalised.append(item)
    if len(normalised) > 25:
        raise ValidationError("A feed can contain at most 25 subreddits.")
    if not query and not normalised:
        raise ValidationError("A feed must have a query or at least one subreddit.")
    if isinstance(interval_minutes, bool) or not isinstance(interval_minutes, int):
        raise ValidationError("Interval must be a whole number from 5 to 1440.")
    if interval_minutes < 5 or interval_minutes > 1440:
        raise ValidationError("Interval must be from 5 to 1440 minutes.")
    if max_age_days not in (None, ""):
        if isinstance(max_age_days, bool) or not isinstance(max_age_days, int):
            raise ValidationError("Maximum post age must be empty or a whole number from 1 to 365.")
        if max_age_days < 1 or max_age_days > 365:
            raise ValidationError("Maximum post age must be from 1 to 365 days.")
    else:
        max_age_days = None
    if feed_count >= 50:
        raise ValidationError("The Tracker supports at most 50 feeds.")
    return {
        "name": name.strip(),
        "query": query,
        "subreddits": normalised,
        "interval_minutes": interval_minutes,
        "max_age_days": max_age_days,
    }
