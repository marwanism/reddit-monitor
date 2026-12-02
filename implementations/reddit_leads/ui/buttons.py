from __future__ import annotations

import re


PATTERN = re.compile(r"^rt:(resp|done|dismiss):([a-z0-9_]+)$")


def parse_button_id(custom_id: str) -> tuple[str, str] | None:
    match = PATTERN.fullmatch(custom_id or "")
    if not match:
        return None
    action = {"resp": "responded", "done": "done", "dismiss": "dismiss"}[match.group(1)]
    return action, match.group(2)
