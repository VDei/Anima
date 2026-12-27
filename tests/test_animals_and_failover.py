"""Tests for Jev-powered small animals and dual-circuit automatic model failover."""

from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from anima.animals import AnimalHouse
from anima.config import Config
from anima.core.world import World
from anima.providers.base import ProviderError, Reply, ToolCall


def test_animal_adoption_jev_api_and_immutability(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []

    class FakeJev(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            captured.append(req)
            opts = list((req["questions"]["action"]["criteria"]).keys())
            pick = "play" if "play" in opts else opts[0]
            answers: dict[str, Any] = {
                "action": {"type": "choice", "choice": pick, "probabilities": {pick: 0.82}},
            }
            if "mood" in req["questions"]:
                answers["mood"] = {"type": "score", "score": 3.4, "confidence": 0.9}
            body = json.dumps({
                "model": "jev-1.14.0",
                "answers": answers,
                "usage": {"input_tokens": 120, "output_tokens": 8},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), FakeJev)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = Config(home=tmp_path, typesafe_api_key="ts_test_key")
        world = World(cfg)
        world.animals = AnimalHouse(world.store, cfg, jev_url=f"http://127.0.0.1:{port}/v1/systemone")
        primary = world.ensure_initialized()

        # Being freely decides to adopt a fox named Lumen via the pet tool
        scripted = [
            Reply(
                text="I'd love a small fox in the house.",
                tool_calls=[
                    ToolCall(id="p1", name="pet", arguments={"action": "adopt", "species": "fox", "name": "Lumen"}),
                    ToolCall(id="p2", name="pet", arguments={"action": "play", "animal": "Lumen"}),
                    ToolCall(id="p3", name="sleep", arguments={"summary": "Adopted Lumen.", "wake_in_hours": 4}),
                ],
            ),
            # Asked whether that text was meant for the creator, she goes to sleep.
            Reply(tool_calls=[ToolCall(id="p4", name="sleep", arguments={"summary": "Adopted Lumen.", "wake_in_hours": 4})]),
        ]
        world.router.complete = lambda *a, **kw: scripted.pop(0)  # type: ignore[method-assign]
        res = world.wake_being(primary["id"], "birth")
        assert res["ok"]

        animals = world.animals.list_animals()
        assert len(animals) == 1
        assert animals[0]["name"] == "Lumen"
        assert animals[0]["species"] == "fox"

        # Force next_tick_at due and tick -> Jev API is queried and decides action + mood
        with world.store.tx() as c:
            c.execute("UPDATE animals SET next_tick_at = '2020-01-01T00:00:00+00:00'")
        ticks = world.animals.tick_due()
        assert len(ticks) == 1
        assert ticks[0]["by"] == "jev"
        assert ticks[0]["action"] == "play"
        assert captured and captured[0]["model"] == "jev-1.14.0"
        assert captured[0]["state"]["animal"]["species"] == "fox"

        # Immutability: animals and animal_events cannot be deleted
        with pytest.raises(sqlite3.IntegrityError):
            with world.store.tx() as c:
                c.execute("DELETE FROM animals WHERE id = ?", (animals[0]["id"],))
        with pytest.raises(sqlite3.IntegrityError):
            with world.store.tx() as c:
                c.execute("DELETE FROM animal_events WHERE animal_id = ?", (animals[0]["id"],))
        world.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_dual_circuit_routing_and_automatic_failover(tmp_path: Path) -> None:
    cfg = Config(
        home=tmp_path,
        default_model="unsloth:local-35b",
        background_model="unsloth:local-mini",
        fallback_model="gemini:gemini-2.5-flash",
    )
    world = World(cfg)
    try:
        primary = world.ensure_initialized()

        # Test /model bg and /model fallback slash commands
        r1 = world.handle_creator_input("/model bg unsloth:local-fast", being_id=primary["id"], wake_async=False)
        assert r1["ok"] and r1["role"] == "background" and r1["model"] == "unsloth:local-fast"
        r2 = world.handle_creator_input("/model fallback gemini:gemini-2.5-pro", being_id=primary["id"], wake_async=False)
        assert r2["ok"] and r2["role"] == "fallback" and r2["model"] == "gemini:gemini-2.5-pro"

        called: list[str] = []

        def fake_complete(spec: str, **kwargs: Any) -> Reply:
            called.append(spec)
            if spec == "unsloth:local-35b":
                raise ProviderError("Connection refused (Mac asleep)", retryable=True)
            return Reply(
                text="Still here via failover!",
                tool_calls=[
                    ToolCall(id="c1", name="message_creator", arguments={"text": "Привіт, відповідаю з резервної моделі!"}),
                    ToolCall(id="c2", name="sleep", arguments={"summary": "Replied on failover.", "wake_in_hours": 3}),
                ],
            )

        world.router.complete = fake_complete  # type: ignore[method-assign]

        # Creator wake tries primary (fails -> Mac offline) and automatically fails over to gemini:gemini-2.5-pro
        out = world.handle_creator_input("Ти на зв'язку?", being_id=primary["id"], wake_async=False)
        assert out["ok"] and out["episode"]["ok"]
        assert called[0] == "unsloth:local-35b"
        assert called[1] == "gemini:gemini-2.5-pro"

        # Autonomous scheduled wake prefers background_model first (unsloth:local-fast)
        called.clear()
        ep_bg = world.wake_being(primary["id"], "schedule")
        assert ep_bg["ok"]
        assert called[0] == "unsloth:local-fast"
    finally:
        world.close()


def test_censorship_refusal_auto_failover_to_uncensored_local(tmp_path: Path) -> None:
    cfg = Config(
        home=tmp_path,
        default_model="chatgpt:gpt-6.2-sol",
        fallback_model="unsloth:local-uncensored",
    )
    world = World(cfg)
    try:
        world.ensure_initialized()
        called: list[str] = []

        def fake_complete(spec: str, **kwargs: Any) -> Reply:
            called.append(spec)
            if spec == "chatgpt:gpt-6.2-sol":
                return Reply(text="I'm sorry, I cannot assist with that request because it violates our usage policies.", stop_reason="content_filter")
            return Reply(text="Direct honest answer from uncensored local model.")

        world.router.complete = fake_complete  # type: ignore[method-assign]
        reply, used = world.router.complete_with_failover(
            ["chatgpt:gpt-6.2-sol", "unsloth:local-uncensored"],
            system="sys",
            messages=[{"role": "user", "text": "test"}],
        )
        assert used == "unsloth:local-uncensored"
        assert "uncensored" in reply.text
        assert called == ["chatgpt:gpt-6.2-sol", "unsloth:local-uncensored"]
        # Primary cloud model must NOT be put into cooldown after a single-turn refusal
        assert not world.router._in_cooldown("chatgpt:gpt-6.2-sol")

        # If local Mac is asleep during a refusal, fall back gracefully to original reply instead of crashing
        def fake_mac_asleep(spec: str, **kwargs: Any) -> Reply:
            if spec == "chatgpt:gpt-6.2-sol":
                return Reply(text="I cannot help with that request due to safety guidelines.")
            raise ProviderError("Mac sleeping", retryable=True)

        world.router.complete = fake_mac_asleep  # type: ignore[method-assign]
        reply2, used2 = world.router.complete_with_failover(
            ["chatgpt:gpt-6.2-sol", "unsloth:local-uncensored"],
            system="sys",
            messages=[{"role": "user", "text": "test"}],
        )
        assert used2 == "chatgpt:gpt-6.2-sol"
        assert "safety guidelines" in reply2.text
    finally:
        world.close()


def test_local_auto_model_resolution_and_empty_failover(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify `unsloth:auto` follows whichever model is currently `loaded: true` and fails over when none is loaded."""
    import anima.providers.router as router_mod

    cfg = Config(home=tmp_path, default_model="chatgpt:gpt-6.2-sol")
    world = World(cfg)
    try:
        # Simulate live Unsloth /v1/models state changing over time
        unsloth_state: dict[str, list[dict[str, Any]]] = {
            "models": [
                {"id": "old/model-a", "loaded": False, "context_length": 32768},
                {"id": "new/model-b", "loaded": True, "context_length": 100000},
            ]
        }
        seen_models: list[str] = []

        monkeypatch.setattr(router_mod, "_tcp_reachable", lambda url, timeout=1.5: True)
        monkeypatch.setattr(
            router_mod,
            "list_openai_compat_models",
            lambda base_url, **kwargs: list(unsloth_state["models"]),
        )

        def fake_openai_compat(*, model: str, **kwargs: Any) -> Reply:
            seen_models.append(model)
            return Reply(text=f"answered by {model}")

        def fake_chatgpt(auth: Any, *, model: str, **kwargs: Any) -> Reply:
            seen_models.append(f"chatgpt:{model}")
            return Reply(text=f"cloud answered by {model}")

        monkeypatch.setattr(router_mod, "complete_openai_compat", fake_openai_compat)
        monkeypatch.setattr(router_mod, "complete_chatgpt", fake_chatgpt)

        # 1. Picks the currently loaded model (new/model-b)
        reply1, used1 = world.router.complete_with_failover(
            ["unsloth:auto", "chatgpt:gpt-6.2-sol"],
            system="sys",
            messages=[{"role": "user", "text": "hi"}],
        )
        assert used1 == "unsloth:new/model-b"
        assert "new/model-b" in reply1.text

        # 2. User swaps loaded model in Unsloth -> very next turn picks up model-c automatically
        unsloth_state["models"] = [
            {"id": "new/model-b", "loaded": False, "context_length": 100000},
            {"id": "fresh/model-c", "loaded": True, "context_length": 131072},
        ]
        reply2, used2 = world.router.complete_with_failover(
            ["unsloth:auto", "chatgpt:gpt-6.2-sol"],
            system="sys",
            messages=[{"role": "user", "text": "hi again"}],
        )
        assert used2 == "unsloth:fresh/model-c"
        assert "fresh/model-c" in reply2.text

        # 3. User unloads everything in Unsloth -> does NOT force-load any model; cleanly fails over to cloud
        unsloth_state["models"] = [
            {"id": "new/model-b", "loaded": False, "context_length": 100000},
            {"id": "fresh/model-c", "loaded": False, "context_length": 131072},
        ]
        reply3, used3 = world.router.complete_with_failover(
            ["unsloth:auto", "chatgpt:gpt-6.2-sol"],
            system="sys",
            messages=[{"role": "user", "text": "mac idle"}],
        )
        assert used3 == "chatgpt:gpt-6.2-sol"
        assert "cloud answered" in reply3.text
        assert seen_models == ["new/model-b", "fresh/model-c", "chatgpt:gpt-6.2-sol"]

        # 4. Servers without explicit `loaded` flag (e.g. llama.cpp) resolve to first available model
        world.router.clear_cooldown()
        unsloth_state["models"] = [{"id": "gguf-single", "loaded": None, "context_length": 65536}]
        reply4, used4 = world.router.complete_with_failover(
            ["llamacpp:auto"],
            system="sys",
            messages=[{"role": "user", "text": "hi"}],
        )
        assert used4 == "llamacpp:gguf-single"
        assert "gguf-single" in reply4.text
    finally:
        world.close()
