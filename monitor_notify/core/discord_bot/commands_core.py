"""Core Discord commands.

Two commands, both administrator-only, both present in every deployment:

  /report [which=both|logs|health]
      Builds the requested reports and attaches them as text files.
      Reports can be long, so they are sent as attachments rather than
      inline messages.

  /health
      A brief inline summary of the fleet's health. Shows one line per
      container: role, state, sample count, and how long ago the last
      sample arrived. This is the "is everything OK right now" command;
      /report health is the "show me the full duty cycle" command.

Both commands wrap synchronous report builders in asyncio.to_thread so
a few hundred milliseconds of log parsing does not stall the event
loop. The report builders live in core.observability.reporting.
"""
from __future__ import annotations

import asyncio
import io
import logging
from typing import List, Optional

import discord
from discord import app_commands

from ..config import MONITOR_PEER_URLS
from ..observability.health_aggregator import (
    ContainerSamples,
    fetch_all_peers,
    local_samples,
)
from ..observability.reporting import (
    build_fleet_health_report,
    build_log_report,
)

logger = logging.getLogger(__name__)

MAX_CAPTION_CHARS = 500


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _attach_report_file(text: str, filename: str) -> discord.File:
    return discord.File(
        io.BytesIO(text.encode("utf-8")),
        filename=filename,
    )


def _caption(parts: List[str]) -> str:
    joined = "; ".join(parts)
    caption = f"Reports for the current run: {joined}."
    if len(caption) > MAX_CAPTION_CHARS:
        caption = caption[: MAX_CAPTION_CHARS - 3] + "..."
    return caption


def _build_health_brief() -> List[ContainerSamples]:
    """Fetch the local container plus every configured peer, non-blocking
    caller runs this in a thread."""
    containers: List[ContainerSamples] = [local_samples()]
    if MONITOR_PEER_URLS:
        containers.extend(fetch_all_peers(list(MONITOR_PEER_URLS)))
    return containers


def _render_brief(containers: List[ContainerSamples]) -> str:
    """Render a short inline summary of each container's current state."""
    lines: List[str] = ["**Fleet health**"]
    for c in containers:
        if not c.reachable:
            lines.append(
                f"`{c.container_id}` — unreachable ({c.error})"
            )
            continue

        role = c.role or "unknown"
        if not c.samples:
            lines.append(f"`{c.container_id}` (role={role}) — no samples yet")
            continue

        latest = c.samples[-1]
        state = latest.state
        blocked = ", ".join(latest.blocked_sources) or "-"
        lines.append(
            f"`{c.container_id}` (role={role}) — **{state}** "
            f"({len(c.samples)} samples, blocked: {blocked})"
        )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Command registration
# ---------------------------------------------------------------------------

def register_core_commands(bot: discord.Client) -> None:

    @bot.tree.command(
        name="report",
        description="Generate diagnostic reports for the current run.",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.choices(which=[
        app_commands.Choice(name="Both (default)", value="both"),
        app_commands.Choice(name="Logs only", value="logs"),
        app_commands.Choice(name="Health only", value="health"),
    ])
    async def report(
        interaction: discord.Interaction,
        which: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        selection = which.value if which is not None else "both"
        await interaction.response.defer(ephemeral=True, thinking=True)

        files: List[discord.File] = []
        caption_parts: List[str] = []

        if selection in ("both", "logs"):
            try:
                log_text = await asyncio.to_thread(build_log_report)
            except Exception:
                logger.exception("Failed to build log report.")
                log_text = "Failed to build log report; see application logs."
            files.append(_attach_report_file(log_text, "logs.txt"))
            caption_parts.append(
                f"log summary ({len(log_text.splitlines())} lines)"
            )

        if selection in ("both", "health"):
            try:
                health_text = await asyncio.to_thread(build_fleet_health_report)
            except Exception:
                logger.exception("Failed to build health report.")
                health_text = "Failed to build health report; see application logs."
            files.append(_attach_report_file(health_text, "health.txt"))
            caption_parts.append(
                f"fleet health duty-cycle ({len(health_text.splitlines())} lines)"
            )

        if not files:
            await interaction.followup.send(
                "No reports were requested.", ephemeral=True,
            )
            return

        await interaction.followup.send(
            _caption(caption_parts),
            files=files,
            ephemeral=True,
        )

    @bot.tree.command(
        name="health",
        description="Show a brief inline summary of the fleet's health.",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def health(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            containers = await asyncio.to_thread(_build_health_brief)
            summary = _render_brief(containers)
        except Exception:
            logger.exception("Failed to build health summary.")
            await interaction.followup.send(
                "Failed to build health summary; see application logs.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(summary, ephemeral=True)