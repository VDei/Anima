"""Tests for OpenCode Go `/v1/models` catalog parsing and privacy filtering.

All test data is synthetic.
"""

from __future__ import annotations

from anima.providers.opencode_go import parse_opencode_go_catalog, parse_opencode_go_model


def test_parse_opencode_go_filters_and_privacy_blocks() -> None:
    # Model without 'go' metadata is excluded (e.g. separate pay-as-you-go entry)
    assert parse_opencode_go_model({"id": "external-only", "type": "chat"}) is None

    payload = {
        "data": [
            {
                "id": "model-safe",
                "name": "Safe Reasoning",
                "type": "chat",
                "go": {"training": False, "zdr": True, "featured": True},
                "capabilities": {
                    "tools": {"supported": True},
                    "temperature": False,
                    "reasoning": {"supported": True, "effort": ["low", "medium", "high"], "default": {"type": "effort", "value": "medium"}},
                },
                "modalities": {"input": ["text/plain", "image/png"]},
                "limit": {"context": 200000},
                "api": {"chat-completions": {"compatibility": {"reasoning_field": "reasoning_content"}}},
            },
            {
                "id": "model-train",
                "name": "Training Enabled",
                "type": "chat",
                "go": {"training": True, "zdr": False},
                "capabilities": {"tools": {"supported": True}},
            },
            {
                "id": "model-embed",
                "name": "Embedding Model",
                "type": "embedding",
                "go": {"training": False},
            },
            {
                "id": "model-no-tools",
                "name": "Chat No Tools",
                "type": "chat",
                "go": {"training": False},
                "capabilities": {"tools": {"supported": False}},
            },
        ]
    }
    cat = parse_opencode_go_catalog(payload)
    assert cat["status"] == "ok"
    assert cat["compatible_count"] == 1
    assert cat["blocked_ids"] == ["model-train"]
    assert cat["no_temperature_ids"] == ["model-safe"]

    by_id = {m["id"]: m for m in cat["models"]}
    assert by_id["model-safe"]["compat"] == "compatible"
    assert by_id["model-safe"]["supports_images"] is True
    assert by_id["model-safe"]["default_effort"] == "medium"
    assert by_id["model-safe"]["specs"]["high"] == "opencode_go:model-safe@high"
    assert by_id["model-train"]["compat_reason"] == "training_privacy_blocked"
    assert by_id["model-embed"]["compat_reason"] == "non_chat"
    assert by_id["model-no-tools"]["compat_reason"] == "no_tools"
