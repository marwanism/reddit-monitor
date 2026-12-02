import asyncio

from implementations.reddit_leads.repository import RedditRepository
from implementations.reddit_leads.config_sync import serialise_config, sync_config


class Author:
    bot = True


class Message:
    def __init__(self, content):
        self.content = content
        self.author = Author()
        self.edits = []

    async def edit(self, content):
        self.edits.append(content)
        self.content = content

    async def delete(self):
        self.deleted = True


class Channel:
    def __init__(self, messages):
        self._messages = messages
        self.sent = []

    async def history(self, limit):
        for message in self._messages:
            yield message

    async def send(self, content):
        self.sent.append(content)


def test_config_serialise_and_sync_is_idempotent():
    repo = RedditRepository()
    feed = repo.create_feed("Dev", query="developer")
    desired = dict(serialise_config(repo))
    global_message = desired["global"]
    feed_message = desired[feed.id]
    channel = Channel([
        Message(global_message),
        Message(feed_message),
    ])
    asyncio.run(sync_config(repo, channel))
    assert channel.sent == []
    assert not hasattr(channel._messages[0], "deleted")
