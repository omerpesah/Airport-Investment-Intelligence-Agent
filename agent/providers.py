"""OpenAI fallback provider for the agent's LLM loop.

The orchestrator is written natively against the Anthropic Messages API. When an
Anthropic call fails *after the SDK's own retries*, the orchestrator falls back to
OpenAI's Chat Completions API. To keep the orchestrator loop untouched, this module
does all the impedance-matching:

  * `tools_to_openai`      -- Anthropic tool schema  -> OpenAI `tools`
  * `messages_to_openai`   -- Anthropic transcript    -> OpenAI `messages`
  * `call_openai`          -- calls OpenAI and returns an Anthropic-SHAPED response
                              (a shim exposing `.stop_reason` and `.content` blocks
                              with `.type` / `.text` / `.id` / `.name` / `.input`)
  * `to_history_blocks`    -- normalize ANY response's content (Anthropic SDK objects
                              or our shim) into plain Anthropic-format dicts before it
                              is stored in the transcript, so a conversation that mixes
                              providers across rounds still serializes for either API.

The deterministic engine and data tools are unaffected -- this only swaps which model
narrates tool results. The LLM still never computes numbers.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Dict, List, Optional

logger = logging.getLogger("aia.agent")

# Any OpenAI chat model with tool calling. gpt-4o is a safe default that accepts
# the classic `max_tokens` parameter used below.
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
OPENAI_MAX_RETRIES = int(os.getenv("OPENAI_MAX_RETRIES", "3"))


# ---------------------------------------------------------------------------
# Anthropic-shaped response shim. The orchestrator reads `.stop_reason` and
# iterates `.content` blocks by attribute; these quack exactly like the SDK's.
# ---------------------------------------------------------------------------
class _TextBlock:
    type = "text"

    def __init__(self, text: str):
        self.text = text


class _ToolUseBlock:
    type = "tool_use"

    def __init__(self, id: str, name: str, input: Dict):
        self.id = id
        self.name = name
        self.input = input


class _Response:
    """Minimal stand-in for anthropic's Message: `.stop_reason` + `.content`."""

    def __init__(self, stop_reason: str, content: List):
        self.stop_reason = stop_reason
        self.content = content


def _get(block, attr: str):
    """Read an attribute from a block that may be a dict OR an object (SDK/shim)."""
    if isinstance(block, dict):
        return block.get(attr)
    return getattr(block, attr, None)


# ---------------------------------------------------------------------------
# Availability + client.
# ---------------------------------------------------------------------------
def openai_available() -> bool:
    """True only if a key is present AND the SDK is importable."""
    if not os.getenv("OPENAI_API_KEY"):
        return False
    try:
        import openai  # noqa: F401
    except ImportError:
        return False
    return True


def _client():
    import httpx
    from openai import OpenAI

    # Honor the same corporate-TLS config the data layer uses (AIA_CA_BUNDLE /
    # AIA_INSECURE_TLS). The OpenAI SDK uses httpx, so route it through a client
    # configured with _tls_verify()'s CA path / False / True.
    from data_tools.base import _tls_verify

    return OpenAI(
        api_key=os.getenv("OPENAI_API_KEY"),
        max_retries=OPENAI_MAX_RETRIES,
        http_client=httpx.Client(verify=_tls_verify()),
    )


# ---------------------------------------------------------------------------
# Anthropic -> OpenAI translation.
# ---------------------------------------------------------------------------
def tools_to_openai(tools: List[Dict]) -> List[Dict]:
    """Anthropic tool entries (name/description/input_schema) -> OpenAI functions."""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t["input_schema"],
            },
        }
        for t in tools
    ]


def _user_to_openai(content) -> List[Dict]:
    # A user turn is either plain text or a batch of tool_result blocks.
    if isinstance(content, str):
        return [{"role": "user", "content": content}]
    out = []
    for block in content:
        if _get(block, "type") == "tool_result":
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": _get(block, "tool_use_id"),
                    "content": _as_text(_get(block, "content")),
                }
            )
    return out


def _assistant_to_openai(content) -> Dict:
    if isinstance(content, str):
        return {"role": "assistant", "content": content}
    text_parts: List[str] = []
    tool_calls: List[Dict] = []
    for block in content:
        btype = _get(block, "type")
        if btype == "text":
            text_parts.append(_get(block, "text") or "")
        elif btype == "tool_use":
            tool_calls.append(
                {
                    "id": _get(block, "id"),
                    "type": "function",
                    "function": {
                        "name": _get(block, "name"),
                        "arguments": json.dumps(_get(block, "input") or {}, default=str),
                    },
                }
            )
    msg: Dict = {"role": "assistant", "content": "".join(text_parts).strip() or None}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return msg


def messages_to_openai(system: str, messages: List[Dict]) -> List[Dict]:
    """Translate the Anthropic-format transcript into OpenAI chat messages.

    Anthropic keeps the system prompt out of `messages`; OpenAI wants it as the
    first `system` message. Tool results (a single Anthropic user message holding
    many `tool_result` blocks) expand into one OpenAI `tool` message each.
    """
    out: List[Dict] = [{"role": "system", "content": system}]
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role == "user":
            out.extend(_user_to_openai(content))
        elif role == "assistant":
            out.append(_assistant_to_openai(content))
    return out


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, default=str)


# ---------------------------------------------------------------------------
# OpenAI -> Anthropic-shaped response.
# ---------------------------------------------------------------------------
def _openai_to_response(resp) -> _Response:
    choice = resp.choices[0]
    message = choice.message
    blocks: List = []
    if getattr(message, "content", None):
        blocks.append(_TextBlock(message.content))
    tool_calls = getattr(message, "tool_calls", None) or []
    for tc in tool_calls:
        try:
            args = json.loads(tc.function.arguments or "{}")
        except (json.JSONDecodeError, TypeError):
            args = {}
        blocks.append(_ToolUseBlock(id=tc.id, name=tc.function.name, input=args))
    stop_reason = "tool_use" if tool_calls else "end_turn"
    return _Response(stop_reason, blocks)


def call_openai(
    *,
    model: str,
    system: str,
    messages: List[Dict],
    tools: Optional[List[Dict]] = None,
    max_tokens: int = 4096,
) -> _Response:
    """Call OpenAI with an Anthropic-format request; return an Anthropic-shaped response."""
    client = _client()
    kwargs: Dict = {
        "model": model,
        "messages": messages_to_openai(system, messages),
        "max_tokens": max_tokens,
    }
    if tools:
        kwargs["tools"] = tools_to_openai(tools)
    resp = client.chat.completions.create(**kwargs)
    return _openai_to_response(resp)


# ---------------------------------------------------------------------------
# History normalization (provider-agnostic storage).
# ---------------------------------------------------------------------------
def to_history_blocks(content):
    """Convert a response's `.content` (Anthropic SDK objects OR our shim) into
    plain Anthropic-format dicts suitable for re-sending to either provider.

    Storing dicts (not live SDK/shim objects) is what lets the transcript survive
    a provider switch between rounds: Anthropic accepts these dicts directly, and
    `messages_to_openai` already reads blocks via `_get`, which handles dicts.
    """
    if isinstance(content, str):
        return content
    blocks = []
    for block in content:
        btype = _get(block, "type")
        if btype == "text":
            blocks.append({"type": "text", "text": _get(block, "text") or ""})
        elif btype == "tool_use":
            blocks.append(
                {
                    "type": "tool_use",
                    "id": _get(block, "id"),
                    "name": _get(block, "name"),
                    "input": _get(block, "input") or {},
                }
            )
    return blocks
