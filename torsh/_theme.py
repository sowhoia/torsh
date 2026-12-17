"""Shared visual vocabulary and protocol constants.

Kept strictly stdlib-free of heavy dependencies (no libtorrent, textual,
rich, asyncio, or tomli_w) so every layer — config, engine, CLI, TUI — can
import from here without paying startup cost.
"""

from __future__ import annotations

CYAN = "#00e8ff"
MAGENTA = "#ff3cac"
VIOLET = "#8f7fff"
GREEN = "#2effa8"
AMBER = "#ffcf6f"
RED = "#ff5f6d"
DIM = "#6b7394"

STATUS_STYLE: dict[str, tuple[str, str]] = {
    "downloading": ("↓", CYAN),
    "seeding": ("↑", GREEN),
    "paused": ("∥", DIM),
    "queued": ("⋯", AMBER),
    "checking": ("⟳", VIOLET),
    "metadata": ("◌", MAGENTA),
    "moving": ("→", AMBER),
    "error": ("✗", RED),
}

PRIORITY_WORDS: tuple[str, ...] = ("skip", "low", "normal", "high")
QUEUE_MOVES: tuple[str, ...] = ("up", "down", "top", "bottom")
MAX_RATE: int = 2**31 - 1
