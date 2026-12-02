"""Shared Discord-embed-shaped payload builder.

Both notifiers in this package produce the same payload shape, because
the notification payload is written by one role and delivered by
another:

  - In the split architecture, the monitor container's polling engine
    calls `build_payload` and writes the result into the queue. The
    Discord container's consumer later reads the payload back and
    calls `deliver` on it.

  - In the combined role, both steps happen in one process, but the
    shape must still be identical so the code paths do not diverge.

Putting the payload shape in one function means the shape cannot drift
between the two roles.

This function has no dependency on discord.py; the DiscordNotifier
converts the payload to an `discord.Embed` at delivery time.
"""
from __future__ import annotations

from typing import Any, Optional

from ..models import Observation, Watch

DEFAULT_COLOR = 0x4CAF50  # green
MAX_FIELDS = 25
MAX_FIELD_VALUE_CHARS = 1024


def _short(text: str, limit: int = MAX_FIELD_VALUE_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _render_field_value(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:,.2f}"
    return str(value)


def build_discord_payload(
    watch: Watch,
    observation: Observation,
    reason: Optional[str],
) -> dict[str, Any]:
    """Render a watch + observation pair as a Discord-embed-shaped dict.

    The observation's `data` dict is flattened into embed fields.
    Scalar values render as strings; non-scalars are skipped. The dict
    order is preserved so an adapter can control field order by
    ordering its data dict.
    """
    fields: list[dict[str, Any]] = []
    for key, value in (observation.item.data or {}).items():
        rendered = _render_field_value(value)
        if rendered is None or rendered == "":
            continue
        fields.append({
            "name": str(key).replace("_", " ").title(),
            "value": _short(rendered),
            "inline": True,
        })
        if len(fields) >= MAX_FIELDS:
            break

    return {
        "title": observation.item.title or watch.name,
        "description": reason or None,
        "url": observation.item.url,
        "image_url": observation.item.image_url,
        "color": DEFAULT_COLOR,
        "fields": fields,
        "footer": "monitor-notify",
    }