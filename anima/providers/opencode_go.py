"""Dynamic catalog parsing and privacy filtering for OpenCode Go `/v1/models` responses.

Pure stdlib helper with zero hardcoded credentials or private endpoints:
- Filters out non-subscription models (entries without a `go` object).
- Blocks models marked `training=true` (`training_privacy_blocked`).
- Blocks non-chat and tool-less models from agentic routing.
- Extracts supported reasoning effort variants (`@effort`), modalities, and context limits.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from ..config import OPENCODE_GO_URL
from .base import ModelSpec, ProviderError, http_json

VALID_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
API_BASES = {
    "chat-completions": OPENCODE_GO_URL + "/openai/v1",
    "responses": OPENCODE_GO_URL + "/openai/v1",
    "messages": OPENCODE_GO_URL + "/anthropic/v1",
    "generate-content": OPENCODE_GO_URL + "/google/v1beta",
}


class RequestError(ProviderError):
    """Keep the routing decisions that depend on the response body, then discard it."""

    def __init__(self, cause: ProviderError) -> None:
        message = f"OpenCode Go HTTP {cause.status}." if cause.status else "OpenCode Go request failed."
        super().__init__(message, status=cause.status, retryable=cause.retryable, retry_after=cause.retry_after,
                         unreachable=cause.unreachable, content_blocked=cause.content_blocked)
        self._rejected_input = cause.rejected_input
        self._too_long = cause.too_long
        self._wants_no_tools = cause.wants_no_tools

    @property
    def rejected_input(self) -> bool:
        return self._rejected_input

    @property
    def too_long(self) -> bool:
        return self._too_long

    @property
    def wants_no_tools(self) -> bool:
        return self._wants_no_tools


def parse_opencode_go_model(row: dict[str, Any]) -> dict[str, Any] | None:
    """Convert one OpenCode Go `/v1/models` JSON object into safe catalog metadata."""
    if not isinstance(row, dict):
        return None
    mid = row.get("id")
    if not isinstance(mid, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,191}", mid):
        return None
    go_meta = row.get("go")
    if not isinstance(go_meta, dict):
        return None

    model_type = str(row.get("type") or "chat").strip().lower() or "chat"
    name = str(row.get("name") or mid).strip() or mid
    family = str(row.get("family") or "").strip()
    raw_status = str(row.get("status") or "").strip().lower()
    caps = row.get("capabilities") if isinstance(row.get("capabilities"), dict) else {}
    tools_meta = caps.get("tools") if isinstance(caps.get("tools"), dict) else {}
    supports_tools = tools_meta.get("supported") is True
    temp_supported = caps.get("temperature") is not False

    reas = caps.get("reasoning") if isinstance(caps.get("reasoning"), dict) else {}
    reas_supported = reas.get("supported") is True
    raw_efforts = reas.get("effort") if isinstance(reas.get("effort"), list) else []
    efforts: list[str] = []
    seen_eff: set[str] = set()
    for eff_item in raw_efforts:
        eff = str(eff_item or "").strip().lower()
        if reas_supported and eff in VALID_REASONING_EFFORTS and eff not in seen_eff:
            seen_eff.add(eff)
            efforts.append(eff)
    default_effort = ""
    reas_def = reas.get("default")
    if isinstance(reas_def, dict) and str(reas_def.get("type") or "").lower() == "effort":
        dv = str(reas_def.get("value") or "").strip().lower()
        if dv in seen_eff:
            default_effort = dv

    apis_raw = row.get("api") if isinstance(row.get("api"), dict) else {}
    # Catalog entries describe capabilities, never the destination of a credential.
    apis = [key for key, base in API_BASES.items()
            if isinstance(apis_raw.get(key), dict) and apis_raw[key].get("base_url", base) == base]
    rec_api = row.get("recommended_api")
    if rec_api not in apis:
        rec_api = apis[0] if apis else ""
    native_cc = "chat-completions" in apis
    cc_meta = apis_raw.get("chat-completions") if isinstance(apis_raw.get("chat-completions"), dict) else {}
    cc_compat = cc_meta.get("compatibility") if isinstance(cc_meta.get("compatibility"), dict) else {}
    reasoning_field = str(cc_compat.get("reasoning_field") or "").strip()
    if rec_api == "generate-content":
        efforts = [eff for eff in efforts if eff in ("minimal", "low", "medium", "high")]
        if default_effort not in efforts:
            default_effort = ""

    modalities = row.get("modalities") if isinstance(row.get("modalities"), dict) else {}
    inp_mods = modalities.get("input") if isinstance(modalities.get("input"), list) else []
    supports_images = any(str(x or "").lower().startswith("image/") for x in inp_mods)

    limit = row.get("limit") if isinstance(row.get("limit"), dict) else {}
    ctx_raw = limit.get("context")
    ctx_len = int(ctx_raw) if isinstance(ctx_raw, int) and not isinstance(ctx_raw, bool) and ctx_raw > 0 else None

    training = go_meta.get("training") is True
    zdr = go_meta.get("zdr") if isinstance(go_meta.get("zdr"), bool) else None
    featured = bool(go_meta.get("featured", False))
    limited_regions = bool(go_meta.get("limited_regions", False))

    compat = "compatible"
    compat_reason = ""
    if model_type != "chat":
        compat = "incompatible"
        compat_reason = "non_chat"
    elif go_meta.get("training") is not False:
        compat = "incompatible"
        compat_reason = "training_privacy_blocked"
    elif not supports_tools:
        compat = "incompatible"
        compat_reason = "no_tools"
    elif not rec_api:
        compat = "incompatible"
        compat_reason = "unsupported_api"
    elif rec_api == "chat-completions" and reasoning_field not in ("", "reasoning", "reasoning_content"):
        compat = "incompatible"
        compat_reason = "unsupported_reasoning_field"

    return {
        "id": mid,
        "name": name,
        "provider": "opencode_go",
        "type": model_type,
        "status": raw_status,
        "family": family,
        "spec": f"opencode_go:{mid}",
        "efforts": efforts,
        "default_effort": default_effort,
        "specs": {eff: f"opencode_go:{mid}@{eff}" for eff in efforts},
        "recommended_api": rec_api,
        "native_chat_completions": native_cc,
        "supports_tools": supports_tools,
        "supports_images": supports_images,
        "context_length": ctx_len,
        "temperature_supported": temp_supported,
        "reasoning_supported": reas_supported,
        "reasoning_field": reasoning_field,
        "training": training,
        "zdr": zdr,
        "featured": featured,
        "limited_regions": limited_regions,
        "compat": compat,
        "compat_reason": compat_reason,
    }


def parse_opencode_go_catalog(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse a full `/v1/models` response into sorted compatible/blocked catalog metadata."""
    rows = payload.get("data") if isinstance(payload, dict) else []
    models: list[dict[str, Any]] = []
    if isinstance(rows, list):
        for row in rows:
            parsed = parse_opencode_go_model(row)
            if parsed is not None:
                models.append(parsed)
    counts = Counter(m["id"].casefold() for m in models)
    for model in models:
        if counts[model["id"].casefold()] > 1 and model["compat"] == "compatible":
            model.update(compat="incompatible", compat_reason="ambiguous_id")
    models.sort(
        key=lambda m: (
            0 if m["compat"] == "compatible" else 1,
            0 if m["featured"] else 1,
            m["name"].casefold(),
            m["id"].casefold(),
        )
    )
    blocked = frozenset(m["id"] for m in models if m["training"] or m["compat_reason"] == "training_privacy_blocked")
    no_temp = frozenset(m["id"] for m in models if not m["temperature_supported"])
    compatible = [m for m in models if m["compat"] == "compatible"]
    if not models:
        status = "empty"
    elif compatible:
        status = "ok"
    else:
        status = "no_compatible_models"
    return {
        "status": status,
        "models": models,
        "compatible_count": len(compatible),
        "blocked_ids": sorted(blocked),
        "no_temperature_ids": sorted(no_temp),
    }


def configuration_problem(settings: dict[str, Any], model: str, api_key: str, *, key_too: bool) -> str:
    if (settings.get("base_url") != OPENCODE_GO_URL or settings.get("kind") != "opencode_go"
            or settings.get("local") or model.lower() == "auto"):
        return "Choose an OpenCode Go catalog model at the built-in address."
    if key_too and not api_key:
        return "There is no API key for opencode_go here."
    if api_key and (not api_key.isascii() or not api_key.isprintable() or " " in api_key):
        return "Check the format of your OpenCode Go key."
    return ""


def fetch_catalog(timeout: float = 6.0) -> dict[str, Any]:
    """Fetch public metadata without sending the key or any conversation data."""
    try:
        payload = http_json(OPENCODE_GO_URL + "/v1/models", method="GET", timeout=timeout)
    except ProviderError as exc:
        raise ProviderError("OpenCode Go catalog unavailable.", status=exc.status,
                            retryable=exc.retryable, unreachable=True, retry_after=exc.retry_after) from None
    return parse_opencode_go_catalog(payload)


def require_model(spec: ModelSpec, messages: list[dict[str, Any]], timeout: float) -> dict[str, Any]:
    """Revalidate even manual, previously saved and fallback choices at dispatch."""
    catalog = fetch_catalog(timeout=min(6.0, timeout))
    found = next((m for m in catalog["models"] if m["id"] == spec.model), None)
    if not found or found["compat"] != "compatible":
        why = found["compat_reason"] if found else "not_in_catalog"
        raise ProviderError(f"OpenCode Go model unavailable ({why}).", unreachable=True)
    if spec.effort and spec.effort not in found["efforts"]:
        raise ProviderError("Unsupported OpenCode Go reasoning effort.", unreachable=True)
    if not found["supports_images"] and any(m.get("images") for m in messages):
        raise ProviderError("This OpenCode Go model cannot read images.", status=400)
    return found
