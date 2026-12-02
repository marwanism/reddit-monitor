import time

import pytest

from implementations.reddit_leads.repository import RedditRepository
from implementations.reddit_leads.validation import ValidationError


def make_repo():
    return RedditRepository()


def test_feed_validation_and_crud():
    repo = make_repo()
    feed = repo.create_feed(
        "Looking for dev",
        query='"looking for developer"',
        subreddits="ForHire, r/slavelabour",
        interval_minutes=15,
        max_age_days=1,
    )
    assert feed.subreddits == ["forhire", "slavelabour"]
    assert repo.update_feed(feed.id, interval_minutes=30).interval_minutes == 30
    assert repo.delete_feed(feed.id)


@pytest.mark.parametrize("kwargs", [
    {"name": "", "query": "x"},
    {"name": "x", "query": "", "subreddits": ""},
    {"name": "x", "query": "x" * 201},
    {"name": "x", "query": "x", "subreddits": "bad-name"},
    {"name": "x", "query": "x", "interval_minutes": 4},
    {"name": "x", "query": "x", "interval_minutes": True},
    {"name": "x", "query": "x", "max_age_days": 366},
])
def test_feed_validation(kwargs):
    repo = make_repo()
    with pytest.raises(ValidationError):
        repo.create_feed(**kwargs)


def test_post_lifecycle_and_tombstone():
    repo = make_repo()
    feed = repo.create_feed("dev", query="developer")
    now = int(time.time())
    result = repo.record_post({
        "id": "t3_1abc", "sr": "forhire", "title": "Hire me",
        "author": "alice", "url": "https://www.reddit.com/r/forhire/comments/1abc",
        "created": now, "score": 4, "comments": 2, "body": "hello", "bf": False,
    }, feed.id, now)
    assert result.inserted
    assert repo.mark_responded("t3_1abc").ok
    assert repo.mark_done("t3_1abc").ok
    assert repo.dismiss("t3_1abc").ok is False
    assert repo.get_post("t3_1abc").status == "done"


def test_export_import_round_trip():
    repo = make_repo()
    feed = repo.create_feed("dev", query="developer")
    now = int(time.time())
    repo.record_post({
        "id": "t3_1abc", "sr": "forhire", "title": "Hire",
        "url": "https://www.reddit.com/r/forhire/comments/1abc",
        "author": "alice", "created": now, "score": 1, "comments": 0, "body": "",
    }, feed.id, now)
    exported = repo.export_all()
    restored = make_repo()
    restored.import_all(exported)
    assert restored.export_all()["feeds"] == exported["feeds"]
    assert len(restored.list_by_status("new")) == 1


def test_corrupt_import_changes_nothing():
    repo = make_repo()
    feed = repo.create_feed("dev", query="developer")
    before = repo.export_all()
    corrupt = dict(before)
    corrupt["posts"] = [{"reddit_id": "t3_bad", "status": "bogus"}]
    with pytest.raises(ValidationError):
        repo.import_all(corrupt)
    assert repo.export_all()["feeds"] == before["feeds"]
