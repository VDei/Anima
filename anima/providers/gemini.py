"""Google Gemini generateContent API adapter (pure stdlib HTTPS)."""

from __future__ import annotations

import urllib.parse
import uuid
from typing import Any

from .base import ProviderError, Reply, ToolCall, Usage, http_json


def _clean_gemini_schema(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {
            k: _clean_gemini_schema(v)
            for k, v in schema.items()
            if k not in {"additionalProperties", "$schema"}
        }
    if isinstance(schema, list):
        return [_clean_gemini_schema(v) for v in schema]
    return schema


def complete_gemini(
    *,
    base_url: str,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    api_key: str,
    max_tokens: int = 4096,
    temperature: float = 0.75,
    timeout: float = 180.0,
) -> Reply:
    if not api_key:
        raise ProviderError("Missing GEMINI_API_KEY for Gemini provider", unreachable=True)

    encoded_model = urllib.parse.quote(model, safe="")
    url = f"{base_url.rstrip('/')}/v1beta/models/{encoded_model}:generateContent"
    headers = {"x-goog-api-key": api_key}

    # Track tool_call_id -> name for functionResponse
    id_to_name: dict[str, str] = {}
    contents: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        if role == "assistant":
            parts: list[dict[str, Any]] = []
            if msg.get("text"):
                parts.append({"text": msg["text"]})
            for tc in msg.get("tool_calls") or []:
                id_to_name[tc["id"]] = tc["name"]
                parts.append({"functionCall": {"name": tc["name"], "args": tc.get("arguments") or {}}})
            if parts:
                contents.append({"role": "model", "parts": parts})
        elif role == "tool":
            tc_id = msg.get("tool_call_id", "")
            fn_name = msg.get("tool_name") or id_to_name.get(tc_id) or "tool"
            part = {
                "functionResponse": {
                    "name": fn_name,
                    "response": {"result": str(msg.get("content", ""))},
                }
            }
            if contents and contents[-1]["role"] == "user":
                contents[-1]["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part]})
        else:
            text = str(msg.get("text") or msg.get("content") or "")
            parts_u: list[dict[str, Any]] = []
            for img in msg.get("images") or []:
                b64 = img.get("data_b64") or ""
                mime = img.get("mime_type") or "image/jpeg"
                if b64:
                    parts_u.append({"inlineData": {"mimeType": mime, "data": b64}})
            if text or not parts_u:
                parts_u.append({"text": text})
            if contents and contents[-1]["role"] == "user":
                contents[-1]["parts"].extend(parts_u)
            else:
                contents.append({"role": "user", "parts": parts_u})

    payload: dict[str, Any] = {
        "contents": contents,
        "generationConfig": {
            "maxOutputTokens": max_tokens,
            "temperature": temperature,
        },
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        payload["tools"] = [{
            "functionDeclarations": [
                {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": _clean_gemini_schema(t.get("parameters") or {"type": "object", "properties": {}}),
                }
                for t in tools
            ]
        }]

    data = http_json(url, headers=headers, payload=payload, timeout=timeout)
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason")
        raise ProviderError(f"Gemini returned no candidates ({reason or 'no reason given'})", status=400 if reason else None)
    cand = candidates[0]
    parts = (cand.get("content") or {}).get("parts") or []

    texts: list[str] = []
    thoughts: list[str] = []
    tool_calls: list[ToolCall] = []
    for part in parts:
        if part.get("thought") and part.get("text"):
            thoughts.append(str(part["text"]))
        elif "text" in part and part["text"]:
            texts.append(str(part["text"]))
        elif "functionCall" in part:
            fc = part["functionCall"]
            tool_calls.append(ToolCall(
                id=f"gem_{uuid.uuid4().hex[:10]}",
                name=str(fc.get("name") or ""),
                arguments=fc.get("args") if isinstance(fc.get("args"), dict) else {},
            ))

    meta = data.get("usageMetadata") or {}
    return Reply(
        text="\n".join(texts).strip(),
        thinking="\n\n".join(thoughts).strip(),
        tool_calls=tool_calls,
        stop_reason=str(cand.get("finishReason") or "STOP"),
        usage=Usage(
            input_tokens=int(meta.get("promptTokenCount") or 0),
            output_tokens=int(meta.get("candidatesTokenCount") or 0),
        ),
    )
