"""Ollama native /api/chat adapter (supports explicit num_ctx)."""

from __future__ import annotations

import uuid
from typing import Any

from .base import ProviderError, Reply, ToolCall, Usage, http_json, safe_json_loads, split_think_tags


def complete_ollama(
    *,
    base_url: str,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    max_tokens: int = 4096,
    num_ctx: int = 32768,
    temperature: float = 0.75,
    reasoning_effort: str = "",
    timeout: float = 600.0,
) -> Reply:
    url = base_url.rstrip("/") + "/api/chat"
    conv: list[dict[str, Any]] = []
    if system:
        conv.append({"role": "system", "content": system})
    for msg in messages:
        role = msg.get("role", "user")
        if role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": msg.get("text") or ""}
            tcalls = msg.get("tool_calls") or []
            if tcalls:
                entry["tool_calls"] = [
                    {"function": {"name": tc["name"], "arguments": tc.get("arguments") or {}}}
                    for tc in tcalls
                ]
            conv.append(entry)
        elif role == "tool":
            conv.append({"role": "tool", "content": str(msg.get("content", ""))})
        else:
            entry_u: dict[str, Any] = {"role": "user", "content": str(msg.get("text") or msg.get("content") or "")}
            images = [img.get("data_b64") for img in (msg.get("images") or []) if img.get("data_b64")]
            if images:
                entry_u["images"] = images
            conv.append(entry_u)

    payload: dict[str, Any] = {
        "model": model,
        "messages": conv,
        "stream": False,
        "options": {
            "num_ctx": num_ctx,
            "num_predict": max_tokens,
            "temperature": temperature,
        },
    }
    if reasoning_effort and "gpt-oss" in model.lower():  # the only one with levels, and it always thinks
        payload["think"] = {"none": "low", "minimal": "low", "xhigh": "high"}.get(reasoning_effort, reasoning_effort)
    elif reasoning_effort == "none":
        payload["think"] = False
    if tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                },
            }
            for t in tools
        ]

    try:
        data = http_json(url, payload=payload, timeout=timeout, bypass_proxy=True)
    except ProviderError as exc:
        if not exc.wants_no_tools or not payload.pop("tools", None):
            raise
        data = http_json(url, payload=payload, timeout=timeout, bypass_proxy=True)
    msg = data.get("message") or {}
    visible, tag_thinking = split_think_tags(str(msg.get("content") or ""))
    api_thinking = str(msg.get("thinking") or "").strip()
    thinking = "\n\n".join(p for p in (api_thinking, tag_thinking) if p).strip()

    tool_calls: list[ToolCall] = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        tool_calls.append(ToolCall(
            id=f"ollama_{uuid.uuid4().hex[:10]}",
            name=name,
            arguments=safe_json_loads(fn.get("arguments")),
        ))

    usage = Usage(
        input_tokens=int(data.get("prompt_eval_count") or 0),
        output_tokens=int(data.get("eval_count") or 0),
    )
    return Reply(
        text=visible.strip(),
        thinking=thinking,
        tool_calls=tool_calls,
        stop_reason=str(data.get("done_reason") or "stop"),
        usage=usage,
    )


def list_ollama_models(base_url: str, *, timeout: float = 2.0) -> list[dict[str, Any]]:
    url = base_url.rstrip("/") + "/api/tags"
    data = http_json(url, method="GET", timeout=timeout, bypass_proxy=True)
    models: list[dict[str, Any]] = []
    for row in data.get("models") or []:
        if isinstance(row, dict) and row.get("name"):
            kind = f"{row['name']} {(row.get('details') or {}).get('family')}".lower()
            if "embed" not in kind and "bert" not in kind:  # those for the memory cannot talk, and the newest one stands first
                models.append({"id": str(row["name"]), "loaded": None, "context_length": None})
    return models
