"""Google Gemini generateContent API adapter (pure stdlib HTTPS)."""

from __future__ import annotations

import re
import urllib.parse
import uuid
from typing import Any

from .base import ProviderError, Reply, ToolCall, Usage, http_json

_THINKING_BUDGETS = {"none": 0, "minimal": 1024, "low": 1024, "medium": 8192, "high": 24576, "xhigh": 24576, "max": 24576}


def _generation(model: str) -> float:
    """3.1 for gemini-3.1-pro-preview. A name like gemini-flash-latest stands for the newest one, and 0 for another family."""
    match = re.match(r"gemini-(\d+(?:\.\d+)?)?", model.lower())
    return float(match[1] or 99) if match else 0


def _thinking(model: str, effort: str) -> dict[str, Any]:
    """The level of `@effort` as Google translates it, or the nearest one that this model has, or nothing if it has no such setting."""
    generation, name = _generation(model), model.lower()
    if not effort or generation < 2.5:
        return {}
    if generation < 3:
        return {"thinkingBudget": max(_THINKING_BUDGETS[effort], 128 if "pro" in name else 0)}
    level = "minimal" if effort == "none" else effort
    if level == "minimal" and not ("helium" in name or "flash" in name and (generation < 3.8 or "lite" in name)):
        level = "low"
    elif level == "xhigh" and not any(one in name for one in ("neon", "helium", "hydrogen")):
        level = "high"
    elif level == "medium" and "pro" in name and generation == 3:
        level = "high"
    return {"thinkingLevel": level}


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
    temperature: float | None = 0.75,
    reasoning_effort: str = "",
    catalog_effort: bool = False,
    timeout: float = 180.0,
) -> Reply:
    if not api_key:
        raise ProviderError("Missing GEMINI_API_KEY for Gemini provider", unreachable=True)

    encoded_model = urllib.parse.quote(model, safe="")
    url = f"{base_url.rstrip('/')}/v1beta/models/{encoded_model}:generateContent"
    headers = {"x-goog-api-key": api_key}
    # These want every call back with its signature. The two old names lead to newer models since December 2026.
    signed = _generation(model) >= 3 or model.lower() in ("gemini-2.5-flash", "gemini-2.5-pro")

    # Track tool_call_id -> name for functionResponse
    id_to_name: dict[str, str] = {}
    contents: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        if role == "assistant":
            parts: list[dict[str, Any]] = []
            if msg.get("text"):
                parts.append({"text": msg["text"]})
            calls = msg.get("tool_calls") or []
            for i, tc in enumerate(calls):
                id_to_name[tc["id"]] = tc["name"]
                parts.append({"functionCall": {"id": tc["id"], "name": tc["name"], "args": tc.get("arguments") or {}}})
                if tc.get("signature"):
                    parts[-1]["thoughtSignature"] = tc["signature"]
                elif signed and i == 0 and not any(other.get("signature") for other in calls):
                    # The call of another model, or saved by an earlier build. Google names this value for such calls.
                    parts[-1]["thoughtSignature"] = "skip_thought_signature_validator"
            if parts:
                contents.append({"role": "model", "parts": parts})
        elif role == "tool":
            tc_id = msg.get("tool_call_id", "")
            fn_name = msg.get("tool_name") or id_to_name.get(tc_id) or "tool"
            part = {
                "functionResponse": {
                    "id": tc_id,  # the newer models often answer with nothing if it is missing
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

    thinking = ({"thinkingLevel": reasoning_effort} if catalog_effort and reasoning_effort
                else _thinking(model, reasoning_effort))
    settings: dict[str, Any] = {"maxOutputTokens": max_tokens + thinking.get("thinkingBudget", 0)}  # thoughts count as well
    if not signed and temperature is not None:  # for the newer ones Google advises to keep their own temperature
        settings["temperature"] = temperature
    if thinking:
        settings["thinkingConfig"] = thinking
    payload: dict[str, Any] = {"contents": contents, "generationConfig": settings}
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
        raise ProviderError(
            f"Gemini returned no candidates ({reason or 'no reason given'})", status=400 if reason else None,
            content_blocked=str(reason).upper() in {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY"},
        )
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
                id=str(fc.get("id") or f"gem_{uuid.uuid4().hex[:10]}"),
                name=str(fc.get("name") or ""),
                arguments=fc.get("args") if isinstance(fc.get("args"), dict) else {},
                signature=str(part.get("thoughtSignature") or ""),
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
