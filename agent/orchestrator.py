"""LLM orchestration loop (Anthropic, with OpenAI fallback).

Responsibilities (and ONLY these):
  * understand user intent
  * choose which deterministic tools to call and with what arguments
  * narrate the engine's results: reasoning, assumptions, uncertainty, limits
  * handle conversational follow-ups using the running transcript

It must NOT compute metrics, scores, rankings, or recommendations. Those come
exclusively from tool results produced by the deterministic engine.

Provider strategy: every model call goes through `Agent._create`, which calls
Anthropic first. The Anthropic SDK retries transient errors (429/5xx/connection)
itself; only if it still fails do we fall back to OpenAI (see agent/providers.py),
which translates this Anthropic-format transcript to/from OpenAI's Chat Completions
API. The fallback is automatic when OPENAI_API_KEY is set and the `openai` package
is installed; otherwise the original Anthropic error propagates.

Anthropic API differences from OpenAI:
  * client.messages.create() instead of client.chat.completions.create()
  * system prompt is a top-level parameter, not a messages entry
  * response.content is a list of content blocks (TextBlock, ToolUseBlock, ...)
  * stop_reason == "tool_use" indicates tool calls; "end_turn" means done
  * tool block.input is already a dict (not a JSON string)
  * all tool results for a round go in ONE user message with type "tool_result"
  * temperature / top_p / top_k are not accepted on Opus 4.7+; omit them
  * max_tokens is required
"""
from __future__ import annotations

import json
import logging
import os
from typing import Callable, List, Optional

from . import providers
from .memory import Conversation
from .tools_schema import TOOLS, run_tool

DEFAULT_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
MAX_TOOL_ROUNDS = 8
MAX_TOKENS = 4096
# The Anthropic SDK retries transient errors (429/5xx/connection) itself with
# exponential backoff; make the count explicit and tunable rather than implicit.
ANTHROPIC_MAX_RETRIES = int(os.getenv("ANTHROPIC_MAX_RETRIES", "3"))

logger = logging.getLogger("aia.agent")


def _describe_tool(name: str, args: dict) -> str:
    """Human-readable, present-tense description of a tool call for progress UI."""
    if name == "resolve_airport":
        return f"Identifying airport “{args.get('airport', '?')}”…"
    if name == "get_airport_metrics":
        return f"Fetching live metrics for {args.get('airport', '?')}…"
    if name == "evaluate_airport":
        return f"Running the decision engine on {args.get('airport', '?')}…"
    if name == "compare_airports":
        airports = ", ".join(str(a) for a in args.get("airports", [])) or "airports"
        return f"Comparing {airports}…"
    if name == "list_region_airports":
        return f"Listing airports in {args.get('region', 'the region')}…"
    if name == "evaluate_region":
        return f"Evaluating every airport in {args.get('region', 'the region')} (this can take a moment)…"
    return f"Calling {name}…"


def load_system_prompt() -> str:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(here, "system_prompt.md")
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


class LLMNotConfigured(RuntimeError):
    pass


def _client():
    """Lazily build the Anthropic client so the data/engine layers work without a key."""
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise LLMNotConfigured(
            "ANTHROPIC_API_KEY is not set. Add it to your environment or .env file. "
            "The data tools and decision engine work without it, but the chat "
            "explanation layer needs an Anthropic key."
        )
    try:
        from anthropic import Anthropic, DefaultHttpxClient
    except ImportError as exc:  # pragma: no cover
        raise LLMNotConfigured("anthropic package not installed: pip install anthropic") from exc
    # Honor the same corporate-TLS config the data layer uses (AIA_CA_BUNDLE /
    # AIA_INSECURE_TLS). The SDK uses httpx, so route it through a configured
    # client; _tls_verify() returns a CA path, False, or True -- all valid for httpx.
    from data_tools.base import _tls_verify

    return Anthropic(
        api_key=api_key,
        max_retries=ANTHROPIC_MAX_RETRIES,
        http_client=DefaultHttpxClient(verify=_tls_verify()),
    )


class Agent:
    """Stateful agent wrapping a Conversation and the Anthropic tool loop."""

    def __init__(self, model: Optional[str] = None):
        self.model = model or DEFAULT_MODEL
        self.conversation = Conversation(load_system_prompt())

    def ask(
        self,
        user_text: str,
        on_tool: Optional[Callable[[str, dict], None]] = None,
        progress: Optional[Callable[[str], None]] = None,
    ) -> str:
        """Run one user turn to completion. Returns the final assistant text.

        `on_tool(name, args)` is an optional callback for UI ("calling X...").
        `progress(message)` is an optional callback for streaming human-readable
        status lines so a UI can show the agent is working, not stuck.
        """

        def emit(message: str) -> None:
            if progress:
                progress(message)

        client = _client()
        convo = self.conversation
        convo.add_user(user_text)

        emit("Reading your question…")

        for round_idx in range(MAX_TOOL_ROUNDS):
            if round_idx > 0:
                emit("Reviewing the data and deciding the next step…")
            response = self._create(
                emit,
                client,
                system=convo.system_prompt,
                messages=convo.messages,
                tools=TOOLS,
                max_tokens=MAX_TOKENS,
                context=f"round {round_idx + 1}/{MAX_TOOL_ROUNDS}",
            )

            # No tool calls — done.
            if response.stop_reason == "end_turn":
                emit("Writing the explanation…")
                text = next((b.text for b in response.content if b.type == "text"), "")
                convo.add_assistant(providers.to_history_blocks(response.content))
                return text

            # Record the assistant's response (includes tool_use blocks).
            convo.add_assistant(providers.to_history_blocks(response.content))

            # Execute each tool and collect results for one batched user message.
            tool_results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                name = block.name
                args = block.input  # already a dict, not a JSON string
                emit(_describe_tool(name, args))
                if on_tool:
                    on_tool(name, args)
                result = run_tool(name, args)
                self._update_focus(name, args, result)
                tool_results.append({
                    "tool_use_id": block.id,
                    "content": json.dumps(result, default=str),
                })

            convo.add_tool_results(tool_results)

        # Tool-round budget exhausted; ask the model to wrap up with what it has.
        emit("Wrapping up with the data gathered so far…")
        final = self._create(
            emit,
            client,
            system=convo.system_prompt,
            messages=convo.messages + [
                {
                    "role": "user",
                    "content": "Summarize your findings now using the data already "
                    "gathered. Do not call more tools.",
                }
            ],
            max_tokens=MAX_TOKENS,
            context="final wrap-up",
        )
        text = next((b.text for b in final.content if b.type == "text"), "")
        convo.add_assistant(providers.to_history_blocks(final.content))
        return text

    def _create(
        self,
        emit: Callable[[str], None],
        client,
        *,
        system: str,
        messages: list,
        max_tokens: int,
        tools: Optional[list] = None,
        context: str = "",
    ):
        """Call Anthropic; on failure after its own retries, fall back to OpenAI.

        Returns an object exposing `.stop_reason` and `.content` blocks regardless
        of which provider answered, so the caller stays provider-agnostic. If
        Anthropic fails and OpenAI is not configured, the Anthropic error is re-raised.
        """
        kwargs = {
            "model": self.model,
            "system": system,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if tools is not None:
            kwargs["tools"] = tools
        try:
            return client.messages.create(**kwargs)
        except Exception:
            logger.exception(
                "Anthropic call failed after %d retries (%s, model=%s)",
                ANTHROPIC_MAX_RETRIES, context or "request", self.model,
            )
            if not providers.openai_available():
                logger.error(
                    "OpenAI fallback unavailable (set OPENAI_API_KEY and "
                    "`pip install openai`); re-raising the Anthropic error."
                )
                raise
            emit(f"Anthropic unavailable — falling back to OpenAI ({providers.OPENAI_MODEL})…")
            logger.warning(
                "Falling back to OpenAI (model=%s, %s).",
                providers.OPENAI_MODEL, context or "request",
            )
            return providers.call_openai(
                model=providers.OPENAI_MODEL,
                system=system,
                messages=messages,
                tools=tools,
                max_tokens=max_tokens,
            )

    def _update_focus(self, name: str, args: dict, result: dict) -> None:
        """Track recently discussed airports/regions for follow-up context."""
        convo = self.conversation
        if name in ("get_airport_metrics", "evaluate_airport") and "airport" in args:
            convo.note_airports([str(args["airport"]).upper()])
        if name == "compare_airports":
            convo.note_airports([str(a).upper() for a in args.get("airports", [])])
        if name in ("list_region_airports", "evaluate_region") and "region" in args:
            convo.note_region(args["region"])
