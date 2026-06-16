"""Lightweight conversation memory for follow-up questions.

Holds the running message list (for the LLM) plus a small "focus" of recently
discussed airports/regions, so a follow-up like "what about the second one?" or
"compare it to SFO" has context. The LLM still does the resolving; this just
keeps the transcript and a hint string.

Anthropic API notes:
- system prompt is passed as a top-level `system` parameter, not in messages.
- tool results for a single round must all be in one user message.
"""
from __future__ import annotations

from typing import Dict, List, Optional


class Conversation:
    def __init__(self, system_prompt: str):
        self.system_prompt = system_prompt
        self.messages: List[Dict] = []  # system is passed separately to the API
        self.recent_airports: List[str] = []
        self.recent_region: Optional[str] = None

    def add_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def add_assistant(self, content) -> None:
        # content is either a string or a list of Anthropic content blocks.
        self.messages.append({"role": "assistant", "content": content})

    def add_tool_results(self, results: List[Dict]) -> None:
        """Add all tool results for one round as a single user message.

        Each entry in `results` must have keys `tool_use_id` and `content`.
        """
        self.messages.append({
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": r["tool_use_id"],
                    "content": r["content"],
                }
                for r in results
            ],
        })

    def note_airports(self, codes: List[str]) -> None:
        for c in codes:
            if c and c not in self.recent_airports:
                self.recent_airports.append(c)
        # keep last 6
        self.recent_airports = self.recent_airports[-6:]

    def note_region(self, region: str) -> None:
        self.recent_region = region

    def focus_hint(self) -> str:
        bits = []
        if self.recent_airports:
            bits.append("Recently discussed airports: " + ", ".join(self.recent_airports))
        if self.recent_region:
            bits.append(f"Recent region: {self.recent_region}")
        return " | ".join(bits)
