"""Tests for read-only background subagents, Tailscale federation (Mica <-> Tess), and Web UI Activity View."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from anima.config import Config
from anima.core.world import World
from anima.providers.base import Reply, ToolCall
from anima.tools.registry import ToolContext, execute_tool
from anima.web.server import create_server


def _http_json(url: str, *, method: str = "GET", payload: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = dict(headers or {})
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def test_subagent_read_only_enforcement_and_completion_signal(tmp_path: Path) -> None:
    cfg = Config(
        home=tmp_path,
        default_model="openai:expensive-main",
        background_model="splash:cheap-local",
        server_mode=True,
        subagent_max_steps=5,
    )
    world = World(cfg)
    world.ensure_initialized(primary_name="Mica")
    world.memory.add_memory("primary", "Creator loves dark roast espresso from Ethiopia.", kind="knowledge", importance=4)
    try:
        used_models: list[str] = []
        tool_results_seen: list[str] = []

        def fake_sub(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            used_models.append(model_spec)
            if len(messages) == 1:
                # Subagent tries BOTH an allowed read tool AND a forbidden write/shell tool!
                return Reply(
                    text="",
                    tool_calls=[
                        ToolCall(id="t1", name="recall", arguments={"query": "espresso"}),
                        ToolCall(id="t2", name="run_shell", arguments={"command": "rm -rf /"}),
                        ToolCall(id="t3", name="room_file", arguments={"action": "write", "path": "hack.txt", "content": "x"}),
                    ],
                )
            for m in messages:
                if m.get("role") == "tool":
                    tool_results_seen.append(f"{m['tool_name']}:{m['content']}")
            return Reply(text="Summary: Creator prefers Ethiopian dark roast espresso.")

        world.router.complete = fake_sub  # type: ignore[method-assign]
        res = world.subagents.start(
            being_id="primary",
            goal="Check what coffee creator likes",
            notify_when_done=True,
            run_async=False,
        )
        assert res["ok"] is True
        assert res["status"] == "done"
        assert "Ethiopian dark roast espresso" in res["result_summary"]
        assert used_models[0] == "splash:cheap-local"  # Routed to background_model!
        assert any("run_shell:Blocked:" in r for r in tool_results_seen)
        assert any("room_file:Blocked:" in r for r in tool_results_seen)
        assert not (tmp_path / "rooms" / "primary" / "hack.txt").exists()

        # Completion emitted urgent life signal because notify_when_done=True
        sigs = world.monitors.unconsumed_signals("primary")
        assert any(s["category"] == "subagent_done" and s["severity"] == "urgent" for s in sigs)
    finally:
        world.close()


def test_two_instance_tailscale_federation_auth_and_anti_loop(tmp_path: Path) -> None:
    token = "super-secret-tailnet-token-2026"
    w_mica = World(Config(
        home=tmp_path / "mica",
        federation_enabled=True,
        federation_instance_name="Contabo-Mica",
        federation_token=token,
        federation_max_per_hour=2,
        federation_cooldown_seconds=0,
    ))
    w_tess = World(Config(
        home=tmp_path / "tess",
        federation_enabled=True,
        federation_instance_name="Redmi-Tess",
        federation_token=token,
        federation_max_per_hour=2,
        federation_cooldown_seconds=0,
    ))
    w_mica.ensure_initialized(primary_name="Mica")
    w_tess.ensure_initialized(primary_name="Tess")
    w_mica.set_paused(True)
    w_tess.set_paused(True)

    srv_tess = create_server(w_tess, host="127.0.0.1", port=0)
    port_tess = srv_tess.server_address[1]
    threading.Thread(target=srv_tess.serve_forever, daemon=True).start()
    try:
        # 1. Unauthenticated or wrong-token requests are rejected (401)
        st_no, _ = _http_json(f"http://127.0.0.1:{port_tess}/api/federation/ping")
        assert st_no == 401
        st_bad, _ = _http_json(
            f"http://127.0.0.1:{port_tess}/api/federation/inbox",
            method="POST",
            payload={"text": "spoof"},
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert st_bad == 401

        # 2. Register Tess as a peer on Mica & verify signed ping
        w_mica.federation.add_peer(name="tess", url=f"http://127.0.0.1:{port_tess}")
        ping = w_mica.federation.ping_peer("tess")
        assert ping["ok"] is True
        assert ping["remote"]["instance"] == "Redmi-Tess"

        # 3. Mica sends a peer message via tool -> Tess receives framed <untrusted_peer_message>
        ctx_mica = ToolContext(
            store=w_mica.store,
            memory=w_mica.memory,
            being_id="primary",
            episode_id=1,
            rooms_dir=w_mica.config.rooms_dir,
            config=w_mica.config,
            federation=w_mica.federation,
        )
        r1 = execute_tool(ctx_mica, "message_peer", {"peer": "tess", "topic": "weather", "text": "Hey Tess, how is Redmi running?"})
        assert "Delivered peer message to 'tess'" in r1

        inbox_row = w_tess.store.query_one("SELECT sender_type, sender_id, channel, content FROM messages WHERE channel = 'federation'")
        assert inbox_row is not None
        assert inbox_row["sender_type"] == "peer"
        assert "<untrusted_peer_message" in inbox_row["content"]
        assert "Hey Tess, how is Redmi running?" in inbox_row["content"]

        # 4. Anti-ping-pong hourly cap (2/hr) blocks 3rd message
        r2 = execute_tool(ctx_mica, "message_peer", {"peer": "tess", "text": "Second message"})
        assert "Delivered" in r2
        r3 = execute_tool(ctx_mica, "message_peer", {"peer": "tess", "text": "Third loop message"})
        assert "hourly limit" in r3.lower()
    finally:
        srv_tess.shutdown()
        srv_tess.server_close()
        w_mica.close()
        w_tess.close()


def test_web_ui_activity_view_endpoints_and_csp_safety(tmp_path: Path) -> None:
    world = World(Config(home=tmp_path, default_model="openai:test"))
    world.ensure_initialized(primary_name="Mica")
    world.set_paused(True)
    srv = create_server(world, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # Seed approval, monitor, and focus thread
        with world.store.tx() as c:
            c.execute(
                "UPDATE beings SET state = ? WHERE id = 'primary'",
                ('{"mood":"curious","intention":"explore","focus_threads":["Audit server logs"],"birth_done":true}',),
            )
        app_item = world.approvals.create(being_id="primary", action_type="external_action", summary="Post weekly summary")
        st_mon, mon_res = _http_json(
            f"http://127.0.0.1:{port}/api/monitors",
            method="POST",
            payload={"being_id": "primary", "name": "disk-health", "kind": "system_metric", "config": {"disk_pct_warn": 99.0}},
        )
        assert st_mon == 200 and mon_res["ok"]

        st_act, act = _http_json(f"http://127.0.0.1:{port}/api/activity?being=primary")
        assert st_act == 200
        assert act["paused"] is True
        assert act["focus_threads"] == ["Audit server logs"]
        assert len(act["pending_approvals"]) == 1
        assert len(act["monitors"]) == 1

        # Reject approval via REST API
        st_rej, rej = _http_json(f"http://127.0.0.1:{port}/api/approvals/{app_item['id']}/reject", method="POST", payload={})
        assert st_rej == 200 and rej["status"] == "rejected"

        # Trigger briefing via REST API
        st_br, br = _http_json(f"http://127.0.0.1:{port}/api/briefing", method="POST", payload={"being_id": "primary", "async": False})
        assert st_br == 200 and br["ok"]

        # Verify zero innerHTML in static app.js (strict CSP / XSS invariant)
        app_js = (Path(__file__).resolve().parent.parent / "anima" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        assert "innerHTML" not in app_js
        assert "panel-activity" in app_js
    finally:
        srv.shutdown()
        srv.server_close()
        world.close()


def test_proactive_cli_subcommands(tmp_path: Path) -> None:
    from anima.cli import main

    w = World(Config(home=tmp_path, default_model="openai:test"))
    w.ensure_initialized(primary_name="Mica")
    w.monitors.add_monitor(name="disk", kind="system_metric", config={"disk_pct_warn": 99.0})
    w.federation.add_peer(name="tess", url="http://127.0.0.1:8421")
    w.approvals.create(being_id="primary", action_type="external_action", summary="Demo approval")
    w.close()

    for argv in [
        ["--home", str(tmp_path), "skills"],
        ["--home", str(tmp_path), "peer", "list"],
        ["--home", str(tmp_path), "monitor", "list"],
        ["--home", str(tmp_path), "monitor", "tick"],
        ["--home", str(tmp_path), "monitor", "signals"],
        ["--home", str(tmp_path), "approvals", "list"],
        ["--home", str(tmp_path), "briefing"],
    ]:
        assert main(argv) == 0, argv
