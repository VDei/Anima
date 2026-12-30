"""Dynamic catalog parsing and privacy filtering for OpenCode Go `/v1/models` responses.

Pure stdlib helper with zero hardcoded credentials or private endpoints:
- Filters out non-subscription models (entries without a `go` object).
- Blocks models marked `training=true` (`training_privacy_blocked`).
- Blocks non-chat and tool-less models from agentic routing.
- Extracts supported reasoning effort variants (`@effort`), modalities, and context limits.
"""

from __future__ import annotations

from typing import Any

VALID_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})


def parse_opencode_go_model(row: dict[str, Any]) -> dict[str, Any] | None:
    """Convert one OpenCode Go `/v1/models` JSON object into safe catalog metadata."""
    if not isinstance(row, dict):
        return None
    mid = str(row.get("id") or "").strip()
    if not mid:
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
    supports_tools = bool(tools_meta.get("supported", model_type == "chat"))
    temp_supported = caps.get("temperature") is not False

    reas = caps.get("reasoning") if isinstance(caps.get("reasoning"), dict) else {}
    reas_supported = bool(reas.get("supported", False))
    raw_efforts = reas.get("effort") if isinstance(reas.get("effort"), list) else []
    efforts: list[str] = []
    seen_eff: set[str] = set()
    for eff_item in raw_efforts:
        eff = str(eff_item or "").strip().lower()
        if eff in VALID_REASONING_EFFORTS and eff not in seen_eff:
            seen_eff.add(eff)
            efforts.append(eff)
    default_effort = ""
    reas_def = reas.get("default")
    if isinstance(reas_def, dict) and str(reas_def.get("type") or "").lower() == "effort":
        dv = str(reas_def.get("value") or "").strip().lower()
        if dv in seen_eff:
            default_effort = dv

    apis_raw = row.get("api") if isinstance(row.get("api"), dict) else {}
    apis = sorted(str(k).strip().lower() for k in apis_raw.keys() if k)
    rec_api = str(row.get("recommended_api") or (apis[0] if apis else "")).strip().lower()
    native_cc = "chat-completions" in apis
    cc_meta = apis_raw.get("chat-completions") if isinstance(apis_raw.get("chat-completions"), dict) else {}
    cc_compat = cc_meta.get("compatibility") if isinstance(cc_meta.get("compatibility"), dict) else {}
    reasoning_field = str(cc_compat.get("reasoning_field") or "").strip()

    modalities = row.get("modalities") if isinstance(row.get("modalities"), dict) else {}
    inp_mods = modalities.get("input") if isinstance(modalities.get("input"), list) else []
    supports_images = any(str(x or "").lower().startswith("image/") for x in inp_mods)

    limit = row.get("limit") if isinstance(row.get("limit"), dict) else {}
    ctx_raw = limit.get("context")
    ctx_len = int(ctx_raw) if isinstance(ctx_raw, int) and not isinstance(ctx_raw, bool) and ctx_raw > 0 else None

    training = bool(go_meta.get("training", False))
    zdr = go_meta.get("zdr") if isinstance(go_meta.get("zdr"), bool) else None
    featured = bool(go_meta.get("featured", False))
    limited_regions = bool(go_meta.get("limited_regions", False))

    compat = "compatible"
    compat_reason = ""
    if model_type != "chat":
        compat = "incompatible"
        compat_reason = "non_chat"
    elif training:
        compat = "incompatible"
        compat_reason = "training_privacy_blocked"
    elif not supports_tools:
        compat = "incompatible"
        compat_reason = "no_tools"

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
    models.sort(
        key=lambda m: (
            0 if m["compat"] == "compatible" else 1,
            0 if m["featured"] else 1,
            m["name"].casefold(),
            m["id"].casefold(),
        )
    )
    blocked = frozenset(m["id"] for m in models if m["training"])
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
