from __future__ import annotations

import json
import time


def serialise_config(repository) -> list[tuple[str, str]]:
    messages: list[tuple[str, str]] = []
    global_epoch = int(repository.get_setting("epoch") or "1")
    global_text = "RTCFG1 " + json.dumps(
        {"t": "global", "epoch": global_epoch, "max_age_days": repository.get_max_age_days()},
        separators=(",", ":"),
    )
    messages.append(("global", global_text))
    for feed in repository.list_feeds():
        value = {
            "t": "feed",
            "id": feed.id,
            "name": feed.name,
            "q": feed.query,
            "subs": feed.subreddits,
            "every": feed.interval_minutes,
            "on": feed.enabled,
        }
        if feed.max_age_days is not None:
            value["age"] = feed.max_age_days
        messages.append((feed.id, "RTCFG1 " + json.dumps(value, separators=(",", ":"))))
    return messages


async def sync_config(repository, channel) -> None:
    desired = dict(serialise_config(repository))
    own_messages = []
    history = getattr(channel, "history", None)
    if history is not None:
        async for message in history(limit=100):
            if getattr(message.author, "bot", False):
                text = getattr(message, "content", "")
                if text.startswith("RTCFG1 "):
                    own_messages.append(message)
    else:
        for message in channel.messages():
            if getattr(message.author, "bot", False):
                text = getattr(message.content, "value", getattr(message, "content", ""))
                if text.startswith("RTCFG1 "):
                    own_messages.append(message)

    found: set[str] = set()
    for message in own_messages:
        text = getattr(message, "content", "")
        marker = "global"
        try:
            value = json.loads(text.split(" ", 1)[1])
            marker = "global" if value.get("t") == "global" else value.get("id", "")
        except Exception:
            continue
        if marker not in desired:
            await message.delete()
            continue
        found.add(marker)
        if text != desired[marker]:
            await message.edit(content=desired[marker])

    for marker, text in desired.items():
        if marker not in found:
            await channel.send(text)
