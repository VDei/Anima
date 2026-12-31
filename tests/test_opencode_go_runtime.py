"""Go catalog, adapters, and stream diagnostics with no external service calls."""

from __future__ import annotations

import json
import logging
from io import BytesIO
from unittest.mock import patch

import pytest

from anima.config import Config, OPENCODE_GO_URL
from anima.providers import chatgpt, opencode_go
from anima.providers.base import ProviderError, parse_model_spec
from anima.providers.router import ModelRouter


def _model(api="chat-completions", name="demo"):
    return {
        "id": name, "name": "Demo", "type": "chat", "api": {api: {}}, "go": {"training": False},
        "capabilities": {"tools": {"supported": True}, "temperature": False,
                         "reasoning": {"supported": True, "effort": ["low", "max"]}},
    }


@pytest.fixture
def router(tmp_path):
    cfg = Config(home=tmp_path, api_keys={"opencode_go": "synthetic-go-secret"})
    return ModelRouter(cfg)


@pytest.mark.parametrize("data, spec", [
    ([], "demo"),
    ([{**_model(), "go": {"training": True}}], "demo"),
    ([{**_model(), "go": {}}], "demo"),
    ([{**_model(), "go": {"training": "false"}}], "demo"),
    ([{**_model(), "go": None}], "demo"),
    ([_model(), {**_model(), "go": {"training": True}}], "demo"),
    ([_model(), _model(name="DEMO")], "demo"),
    ([{**_model(), "capabilities": {"tools": {"supported": False}}}], "demo"),
    ([{**_model(), "api": {"chat-completions": {"base_url": "https://example.test/"}}}], "demo"),
    ([_model(api="unknown")], "demo"),
    ([_model()], "demo@medium"),
    ([_model()], "demo@weird"),
    ([_model()], "auto"),
])
def test_unavailable_models_are_not_contacted(router, data, spec):
    with patch.object(opencode_go, "http_json", return_value={"data": data}), \
            patch("anima.providers.router.complete_openai_compat") as send, \
            patch("anima.providers.router.list_openai_compat_models") as local:
        with pytest.raises(ProviderError):
            router.complete("opencode_go:" + spec, system="", messages=[])
        send.assert_not_called()
        local.assert_not_called()


def test_selection_rechecked_on_every_dispatch(router):
    assert parse_model_spec("unsloth:test@max").model == "test@max"
    router.config.providers["opencode_go"] = {"extra_body": {"model": "other"}}
    train = {**_model(), "go": {"training": True}}
    with patch.object(opencode_go, "http_json", side_effect=[{"data": [_model()]}, {"data": [train]}]), \
            patch("anima.providers.openai_compat.http_json", return_value={"choices": [{"message": {"content": "OK"}}]}) as send:
        reply = router.complete("opencode_go:demo@max", system="system", messages=[{"role": "user", "text": "test"}])
        assert reply.text == "OK"
        assert send.call_args.args[0] == OPENCODE_GO_URL + "/openai/v1/chat/completions"
        payload = send.call_args.kwargs["payload"]
        assert payload["model"] == "demo" and payload["reasoning_effort"] == "max"
        assert "temperature" not in payload
        with pytest.raises(ProviderError, match="training_privacy_blocked"):
            router.complete("opencode_go:demo@max", system="system", messages=[])
        assert send.call_count == 1


@pytest.mark.parametrize("api,name,adapter,path,response", [
    ("messages", "demo", "anthropic", "/anthropic/v1/messages", {"content": [{"type": "text", "text": "OK"}]}),
    ("generate-content", "gemini-4-test", "gemini", "/google/v1beta/models/gemini-4-test:generateContent",
     {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}),
])
def test_non_openai_routes(router, api, name, adapter, path, response):
    with patch.object(opencode_go, "http_json", return_value={"data": [_model(api, name)]}), \
            patch(f"anima.providers.{adapter}.http_json", return_value=response) as send:
        assert router.complete("opencode_go:" + name + "@low", system="", messages=[]).text == "OK"
        assert send.call_args.args[0] == OPENCODE_GO_URL + path
        payload = send.call_args.kwargs["payload"]
        assert "temperature" not in json.dumps(payload)
        if api == "messages":
            assert payload["output_config"]["effort"] == "low"
        else:
            assert payload["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "low"


def test_responses_route_and_private_debug_counters(router, caplog):
    frames = [{"type": "private-event-name"}, {"type": "response.output_text.delta", "delta": "private-text"},
              {"type": "response.output_text.delta", "delta": "private-text"},
              {"type": "response.completed", "response": {"output": []}}]
    wire = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames).encode()
    with caplog.at_level(logging.DEBUG, logger=chatgpt.log.name), \
            patch.object(opencode_go, "http_json", return_value={"data": [_model("responses")]}), \
            patch.object(chatgpt, "_open_stream", return_value=BytesIO(wire)) as send:
        reply = router.complete("opencode_go:demo@low", system="private-prompt", messages=[])
        assert reply.text == "private-textprivate-text"
        request = send.call_args.args[1]
        assert request.full_url == OPENCODE_GO_URL + "/openai/v1/responses"
        assert json.loads(request.data)["reasoning"]["effort"] == "low"
    assert "'frames': 4" in caplog.text and "'repeat_deltas': 1" in caplog.text
    assert "private-" not in caplog.text and "synthetic-go-secret" not in caplog.text


def test_catalog_outage_isolated_and_errors_do_not_echo_keys(router):
    failure = ProviderError("synthetic-go-secret", status=403)
    with patch.object(router, "_probe_local", return_value=([], [])), \
            patch.object(opencode_go, "http_json", side_effect=[failure, failure, {"data": [_model()]}]), \
            patch("anima.providers.openai_compat.http_json", side_effect=failure) as send:
        cloud = router.catalog()["cloud"]
        assert cloud[-1]["status"] == "unavailable" and "synthetic-go-secret" not in json.dumps(cloud)
        for _ in range(2):
            with pytest.raises(ProviderError) as error:
                router.complete("opencode_go:demo", system="", messages=[])
            assert error.value.status == 403 and "synthetic-go-secret" not in str(error.value)
        assert send.call_count == 1


def test_connection_changed_during_catalog_load(router):
    def replaced(*args, **kwargs):
        router.config.api_keys["opencode_go"] = "replacement"
        return {"data": [_model()]}

    with patch.object(opencode_go, "http_json", side_effect=replaced), patch("anima.providers.openai_compat.http_json") as send:
        with pytest.raises(ProviderError, match="changed"):
            router.complete("opencode_go:demo", system="", messages=[])
        send.assert_not_called()


@pytest.mark.parametrize("reason,status", [
    ("maximum context length exceeded", 400),
    ("content policy", 403),
    ("model does not support tools", 400),
    ("bad parameter", 422),
])
def test_redacted_failure_keeps_routing_decisions(router, reason, status):
    original = ProviderError("private-body " + reason, status=status)
    with patch.object(opencode_go, "http_json", return_value={"data": [_model()]}), \
            patch("anima.providers.openai_compat.http_json", side_effect=original), \
            pytest.raises(ProviderError) as caught:
        router.complete("opencode_go:demo", system="", messages=[])
    error = caught.value
    assert (error.too_long, error.rejected_input, error.wants_no_tools) == (
        original.too_long, original.rejected_input, original.wants_no_tools)
    assert "private-body" not in repr(error) + repr(vars(error))
    assert error.__context__ is None and error.__cause__ is None


@pytest.mark.parametrize("field,other", [("reasoning", "reasoning_content"), ("reasoning_content", "reasoning")])
def test_tool_followup_uses_catalog_reasoning_field(router, field, other):
    model = _model()
    model["api"]["chat-completions"]["compatibility"] = {"reasoning_field": field}
    first = {"choices": [{"message": {field: "saved", other: "ignored", "tool_calls": [
        {"id": "tool-1", "function": {"name": "read_note", "arguments": "{}"}}]}}]}
    second = {"choices": [{"message": {"content": "OK"}}]}
    with patch.object(opencode_go, "http_json", return_value={"data": [model]}), \
            patch("anima.providers.openai_compat.http_json", side_effect=[first, second]) as send:
        reply = router.complete("opencode_go:demo", system="", messages=[])
        call = reply.tool_calls[0]
        history = [{"role": "assistant", "thinking": reply.thinking, "tool_calls": [vars(call)]},
                   {"role": "tool", "tool_call_id": call.id, "content": "OK"}]
        router.complete("opencode_go:demo", system="", messages=history)
        assistant = send.call_args.kwargs["payload"]["messages"][0]
        assert assistant[field] == "saved" and other not in assistant
        assert assistant["tool_calls"][0]["id"] == call.id


def test_unknown_reasoning_fields_are_not_used_as_message_keys(router):
    model = _model()
    model["api"]["chat-completions"]["compatibility"] = {"reasoning_field": "content"}
    with patch.object(opencode_go, "http_json", return_value={"data": [model]}), \
            patch("anima.providers.openai_compat.http_json") as send:
        with pytest.raises(ProviderError, match="unsupported_reasoning_field"):
            router.complete("opencode_go:demo", system="", messages=[])
        send.assert_not_called()


def test_generate_content_uses_catalog_efforts_for_aliases(router):
    model = _model("generate-content")
    model["capabilities"]["reasoning"] = {"supported": True, "effort": ["high", "max"],
                                           "default": {"type": "effort", "value": "max"}}
    meta = opencode_go.parse_opencode_go_model(model)
    assert meta["efforts"] == ["high"] and meta["default_effort"] == ""
    response = {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}
    with patch.object(opencode_go, "http_json", return_value={"data": [model]}), \
            patch("anima.providers.gemini.http_json", return_value=response) as send:
        router.complete("opencode_go:demo@high", system="", messages=[])
        assert send.call_args.kwargs["payload"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "high"}
        with pytest.raises(ProviderError, match="effort"):
            router.complete("opencode_go:demo@max", system="", messages=[])
        assert send.call_count == 1
