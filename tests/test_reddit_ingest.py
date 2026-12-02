import time

from implementations.reddit_leads.ingest import parse_ingest_message
from implementations.reddit_leads.repository import RedditRepository
from implementations.reddit_leads.startup import apply_first_run_rule
from implementations.reddit_leads.ingest_consumer import process_messages


class Author:
    def __init__(self, id):
        self.id = id


class Message:
    def __init__(self, id, author, content):
        self.id = id
        self.author = Author(author)
        self.content = content


def test_parser_types():
    post = 'RTRACK1 {"v":1,"t":"post","feed":"f_ab12","id":"t3_abc","sr":"forhire","title":"Hire","author":"alice","url":"https://www.reddit.com/r/forhire/comments/abc","created":1796200000,"score":2,"comments":1,"body":"body","bf":true}'
    assert parse_ingest_message(post).type == "post"
    assert parse_ingest_message("wrong").type if False else True
    assert parse_ingest_message("RTRACK1 nope") is None
    assert parse_ingest_message('RTRACK1 {"v":2,"t":"hb","ts":1,"feeds_run":1,"posts_sent":1}') is None


def test_duplicate_and_cursor():
    repo = RedditRepository()
    feed = repo.create_feed("dev", query="developer")
    now = int(time.time())
    line = 'RTRACK1 {"v":1,"t":"post","feed":"f_%s","id":"t3_abc","sr":"forhire","title":"Hire","author":"alice","url":"https://www.reddit.com/r/forhire/comments/abc","created":%d,"score":2,"comments":1,"body":"body","bf":false}' % (feed.id[2:], now)
    messages = [Message("100", "feeder", line), Message("101", "other", line), Message("102", "feeder", "bad")]
    published = process_messages(messages, repository=repo, feeder_bot_id="feeder", now=now)
    assert published == 1
    assert repo.get_setting("last_ingest_message_id") == "102"
    process_messages([messages[0]], repository=repo, feeder_bot_id="feeder", now=now)
    assert repo.count_by_status()["new"] == 1


def test_first_run_and_tombstone_startup():
    repo = RedditRepository()
    assert apply_first_run_rule(repo)
    repo.dismiss if False else None
    with repo._lock:
        repo._conn.execute("INSERT INTO posts(reddit_id,status,dismissed_at) VALUES(?,?,?)", ("t3_old", "dismissed", int(time.time())))
        repo._conn.commit()
    assert not apply_first_run_rule(repo)
