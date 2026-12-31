"""Anthropic Messages API adapter (pure stdlib HTTPS, zero SDK dependency)."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from .base import ProviderError, Reply, ToolCall, Usage, http_json


def _model_settings(model: str, temperature: float | None, effort: str) -> dict[str, Any]:
    """The temperature for models that still take one (up to Claude 4.6), and the level of `@effort` for those that have levels."""
    match = re.search(r"claude-([a-z]+)-(\d+)(?:[-.](\d{1,2})(?!\d))?", model.lower())
    family, version = (match[1], (int(match[2]), int(match[3] or 0))) if match else ("", (0, 0))
    settings: dict[str, Any] = {"temperature": temperature} if temperature is not None and version < (4, 7) else {}
    if effort and version >= ((4, 5) if family == "opus" else (4, 6)):
        level = {"none": "low", "minimal": "low", "xhigh": "xhigh" if version >= (4, 7) else "high"}.get(effort, effort)
        settings["output_config"] = {"effort": level}
    return settings


def complete_anthropic(
    *,
    base_url: str,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    api_key: str,
    max_tokens: int = 4096,
    temperature: float | None = 0.75,
    reasoning_effort: str = "",
    catalog_effort: bool = False,
    timeout: float = 180.0,
) -> Reply:
    if not api_key:
        raise ProviderError("Missing ANTHROPIC_API_KEY for Anthropic provider", unreachable=True)

    url = base_url.rstrip("/") + "/v1/messages"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }

    conv: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            if msg.get("text"):
                blocks.append({"type": "text", "text": msg["text"]})
            for tc in msg.get("tool_calls") or []:
                blocks.append({
                    "type": "tool_use",
                    "id": tc["id"],
                    "name": tc["name"],
                    "input": tc.get("arguments") or {},
                })
            if blocks:
                conv.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": msg.get("tool_call_id", ""),
                "content": str(msg.get("content", "")),
            }
            if conv and conv[-1]["role"] == "user" and isinstance(conv[-1]["content"], list):
                conv[-1]["content"].append(block)
            else:
                conv.append({"role": "user", "content": [block]})
        else:
            text = str(msg.get("text") or msg.get("content") or "")
            images = msg.get("images") or []
            if images:
                blocks_u: list[dict[str, Any]] = []
                for img in images:
                    b64 = img.get("data_b64") or ""
                    mime = img.get("mime_type") or "image/jpeg"
                    if b64:
                        blocks_u.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
                if text:
                    blocks_u.append({"type": "text", "text": text})
                if conv and conv[-1]["role"] == "user" and isinstance(conv[-1]["content"], list):
                    conv[-1]["content"].extend(blocks_u)
                else:
                    conv.append({"role": "user", "content": blocks_u})
            elif conv and conv[-1]["role"] == "user" and isinstance(conv[-1]["content"], list):
                conv[-1]["content"].append({"type": "text", "text": text})
            elif conv and conv[-1]["role"] == "user" and isinstance(conv[-1]["content"], str):
                conv[-1]["content"] = conv[-1]["content"] + "\n\n" + text
            else:
                conv.append({"role": "user", "content": text})

    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": conv,
        **_model_settings(model, temperature, reasoning_effort),
    }
    if catalog_effort and reasoning_effort:
        payload["output_config"] = {"effort": reasoning_effort}
    if system:
        payload["system"] = system
    if tools:
        payload["tools"] = [
            {
                "name": t["name"],
                "description": t.get("description", ""),
                "input_schema": t.get("parameters") or {"type": "object", "properties": {}},
            }
            for t in tools
        ]

    data = http_json(url, headers=headers, payload=payload, timeout=timeout)
    texts: list[str] = []
    thoughts: list[str] = []
    tool_calls: list[ToolCall] = []

    for block in data.get("content") or []:
        btype = block.get("type")
        if btype == "text":
            texts.append(str(block.get("text") or ""))
        elif btype == "thinking":
            thoughts.append(str(block.get("thinking") or ""))
        elif btype == "tool_use":
            tool_calls.append(ToolCall(
                id=str(block.get("id") or f"anth_{uuid.uuid4().hex[:10]}"),
                name=str(block.get("name") or ""),
                arguments=block.get("input") if isinstance(block.get("input"), dict) else {},
            ))

    if tool_calls and data["content"][-1].get("type") == "tool_use" and data.get("stop_reason") in ("max_tokens", "model_context_window_exceeded"):
        # The reply ends in the middle of this call: half a letter or half a command stands in it.
        tool_calls[-1].arguments = {"_raw_invalid_json": json.dumps(tool_calls[-1].arguments, ensure_ascii=False)}

    u = data.get("usage") or {}
    return Reply(
        text="\n".join(texts).strip(),
        thinking="\n\n".join(thoughts).strip(),
        tool_calls=tool_calls,
        stop_reason=str(data.get("stop_reason") or "end_turn"),
        usage=Usage(
            input_tokens=int(u.get("input_tokens") or 0),
            output_tokens=int(u.get("output_tokens") or 0),
        ),
    )
