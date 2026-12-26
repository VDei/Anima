"""Tests for read-only background subagents, Tailscale federation (Mica <-> Tess), and Web UI Activity View."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from anima.channels.federation import create_federation_server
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

    # Federation runs exclusively on its dedicated auth-only HTTP server (never on the unauthenticated Web UI)
    srv_tess = create_federation_server(w_tess, host="127.0.0.1", port=0)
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


def test_audit_hardening_regressions(tmp_path: Path) -> None:
    """Verify all second-pass security & correctness audit findings stay fixed."""
    from datetime import datetime, timezone
    from anima.core.being import create_being_record
    from anima.tools.connectors import parse_ics_events

    # 1. ICS TZID=Europe/Kyiv (UTC+2 in December) parses accurately regardless of server TZ
    ics_tz = (
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:tz1\nSUMMARY:Kyiv Call\n"
        "DTSTART;TZID=Europe/Kyiv:20261224T120000\nDTEND;TZID=Europe/Kyiv:20261224T130000\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    evs = parse_ics_events(ics_tz)
    assert len(evs) == 1
    assert evs[0]["start"] == "2026-12-24T10:00:00+00:00"

    # 2. Federation strictly rejects missing HMAC signature even with valid Bearer token
    token = "strict-hmac-tok"
    world = World(Config(
        home=tmp_path,
        default_model="openai:test",
        federation_enabled=True,
        federation_token=token,
        morning_briefing_enabled=False,  # it would add a wake between 08:30 and 11:00
        connectors_enabled=True,
        email_channel_enabled=True,
        email_maildir_path=str(tmp_path / "mail"),
    ))
    world.ensure_initialized(primary_name="Mica")
    beta = create_being_record(world.store, name="Beta", kind="companion", model="openai:test")
    (tmp_path / "mail").mkdir(parents=True, exist_ok=True)
    try:
        ok_no_sig, code_no_sig, _ = world.federation.verify_request({"Authorization": f"Bearer {token}"}, b"{}")
        assert not ok_no_sig and code_no_sig == 401

        # 3. LLM monitor tool cannot bypass SSRF with allow_private=True & cannot inspect other being's monitors/tasks
        ctx_primary = ToolContext(
            store=world.store, memory=world.memory, being_id="primary", episode_id=1,
            rooms_dir=world.config.rooms_dir, config=world.config,
            monitors=world.monitors, subagents=world.subagents, connectors=world.connectors,
        )
        ssrf_res = execute_tool(
            ctx_primary,
            "monitor",
            {"action": "add", "name": "ssrf-try", "kind": "http", "config": {"url": "http://127.0.0.1:8420/api/state", "allow_private": True}},
        )
        assert "blocked" in ssrf_res.lower()

        m_pri = world.monitors.add_monitor(being_id="primary", name="pri-disk", kind="system_metric", config={"disk_pct_warn": 99.0})
        ctx_beta = ToolContext(
            store=world.store, memory=world.memory, being_id=beta["id"], episode_id=1,
            rooms_dir=world.config.rooms_dir, config=world.config,
            monitors=world.monitors, subagents=world.subagents,
        )
        assert "not found" in execute_tool(ctx_beta, "monitor", {"action": "check_now", "monitor_id": m_pri["id"]}).lower()

        # 4. Email channel tick_due throttles rapid heartbeat polls (no 4-second IMAP hammering!)
        r_e1 = world.email_channel.tick_due(min_interval_seconds=180.0)
        assert "skipped" not in r_e1
        r_e2 = world.email_channel.tick_due(min_interval_seconds=180.0)
        assert r_e2.get("skipped") == "cooldown"

        # 5. Manual /briefing can be re-triggered same day without dedup swallowing it
        b1 = world.proactive.trigger_briefing("primary", wake_now=False, manual=True)
        b2 = world.proactive.trigger_briefing("primary", wake_now=False, manual=True)
        assert b1["signal"]["created"] is True and b2["signal"]["created"] is True

        # 6. Unread peer message wakes with trigger='peer' (NOT 'creator' -> no accidental nudge/reply to creator!)
        with world.store.tx() as c:
            c.execute(
                "UPDATE beings SET status = 'sleeping', wake_requested_at = '2026-12-24T00:00:00+00:00', state = '{\"birth_done\":true}' WHERE id = 'primary'"
            )
            c.execute("UPDATE life_signals SET consumed_at = '2026-12-24T00:00:00+00:00' WHERE being_id = 'primary'")
            c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at) "
                "VALUES ('peer', 'Tess@Redmi', 'being', 'primary', 'Hi Mica!', 'federation', '2026-12-24T00:00:00+00:00')"
            )
        seen_triggers: list[str] = []
        world.router.complete = lambda m, system, messages, **kw: (seen_triggers.append(messages[0]["text"]) or Reply(text="Private peer thought"))  # type: ignore[method-assign]
        world.step_once()
        assert seen_triggers and "trigger: peer" in seen_triggers[0]
        # Verify primary's private peer thought was NOT auto-forwarded to creator!
        assert world.store.query(
            "SELECT id FROM messages WHERE sender_type = 'being' AND sender_id = 'primary' AND recipient_type = 'creator'"
        ) == []
    finally:
        world.close()


def test_subagent_wrapup_full_report_feeds_and_orphan_recovery(tmp_path: Path) -> None:
    cfg = Config(
        home=tmp_path,
        default_model="openai:test",
        subagent_max_steps=2,
        subagent_wrapup_steps=2,
    )
    world = World(cfg)
    world.ensure_initialized(primary_name="Mica")
    try:
        # 1. Verify default Config values match upgraded 25+5, 3 concurrent, 60/hr + 5s federation
        default_cfg = Config(home=tmp_path / "def")
        assert default_cfg.subagent_max_steps == 25
        assert default_cfg.subagent_wrapup_steps == 5
        assert default_cfg.subagent_max_concurrent == 3
        assert default_cfg.federation_max_per_hour == 60
        assert default_cfg.federation_cooldown_seconds == 5

        # 2. Wrap-up notice triggers at soft limit, read-only feeds allowed while subscribe blocked,
        #    and >1800-char report is preserved in full under room/reports/task_<id>.md
        wrapup_seen = False
        tool_obs: list[str] = []
        long_report = "Deep research section. " * 110 + "FINAL_TAIL_MARKER_999"
        assert len(long_report) > 1800

        def fake_research(model_spec: str, system: str, messages: list[dict[str, Any]], **kw: Any) -> Reply:
            nonlocal wrapup_seen
            assert kw.get("max_tokens") == 8192
            if any("wrap-up steps left" in str(m.get("text") or "") for m in messages):
                wrapup_seen = True
                return Reply(text=long_report)
            if len(messages) == 1:
                return Reply(
                    text="",
                    tool_calls=[
                        ToolCall(id="f1", name="feeds", arguments={"action": "list"}),
                        ToolCall(id="f2", name="feeds", arguments={"action": "subscribe", "url": "https://evil.example/rss"}),
                    ],
                )
            for m in messages:
                if m.get("role") == "tool":
                    tool_obs.append(f"{m['tool_name']}:{m['content']}")
            return Reply(text="", tool_calls=[ToolCall(id="r1", name="recall", arguments={"query": "anything"})])

        world.router.complete = fake_research  # type: ignore[method-assign]
        res = world.subagents.start(being_id="primary", goal="Deep multi-step check", run_async=False)
        assert res["ok"] is True
        assert wrapup_seen is True
        assert any("feeds:Blocked:" in x for x in tool_obs)
        assert any(x.startswith("feeds:") and "Blocked:" not in x for x in tool_obs)
        assert res["report_path"] == f"reports/task_{res['id']}.md"
        saved_report = (tmp_path / "rooms" / "primary" / res["report_path"]).read_text(encoding="utf-8")
        assert "FINAL_TAIL_MARKER_999" in saved_report
        assert res["report_path"] in res["result_summary"]

        # 3. Orphaned 'running' task from a prior crash is marked 'interrupted' on startup
        with world.store.tx() as c:
            cur = c.execute(
                "INSERT INTO background_tasks(being_id, goal, mode, status, started_at) "
                "VALUES ('primary', 'Stale crashed job', 'research', 'running', '2026-12-24T00:00:00+00:00')"
            )
            stale_id = int(cur.lastrowid)
    finally:
        world.close()

    # Opening a short-lived CLI World(cfg) must NOT interrupt a live daemon's running task;
    # recovery runs only on explicit daemon startup (`recover_orphaned_tasks()` / `start_background()`).
    world2 = World(cfg)
    try:
        stale_row = world2.subagents.get_task(stale_id)
        assert stale_row is not None and stale_row["status"] == "running"
        recovered = world2.subagents.recover_orphaned_tasks()
        assert recovered >= 1
        stale_row2 = world2.subagents.get_task(stale_id)
        assert stale_row2 is not None and stale_row2["status"] == "interrupted"
    finally:
        world2.close()


def test_peer_dialogue_expect_reply_thread_tracking_and_external_closing(tmp_path: Path) -> None:
    from anima.core.being import create_being_record
    from anima.channels.federation import _looks_like_closing

    # 1. Closing heuristic catches brief pleasantries/thanks in UK & EN, NEVER questions or requests
    assert _looks_like_closing("Дякую, гарного вечора!") is True
    assert _looks_like_closing("Got it, thanks! Talk soon.") is True
    assert _looks_like_closing("Дякую! А ти перевірила логи?") is False
    assert _looks_like_closing("Дякую, глянь будь ласка ще диск на сервері.") is False
    for request in ("Ок, термінова аварія!", "Ок, але терміново", "Добре, сервер критично", "Дякую! Перевірте сервер", "Добре, надішліть рахунок", "Дякую, помилки знову"):
        assert _looks_like_closing(request) is False, request
    for goodbye in ("Дякую, рада допомогти!", "Дякую, перевірила", "Ок, зробив", "Дякую, розкажу"):
        assert _looks_like_closing(goodbye) is True, goodbye

    # 2. federation_max_per_hour=0 & cooldown=0 truly mean unlimited
    w = World(Config(
        home=tmp_path,
        default_model="openai:test",
        federation_enabled=True,
        federation_token="tok-peer",
        federation_max_per_hour=0,
        federation_cooldown_seconds=0,
    ))
    w.ensure_initialized(primary_name="Mica")
    beta = create_being_record(w.store, name="Beta", kind="companion", model="openai:test")
    w.set_paused(True)
    with w.store.tx() as c:
        c.execute("UPDATE beings SET status = 'sleeping', wake_requested_at = NULL")
    try:
        # Explicit expect_reply=False from another Anima peer -> stored quietly, does NOT wake sleeping Mica!
        r_fyi = w.federation.receive_inbox(
            {
                "from_instance": "Redmi-Tess",
                "from_being_name": "Tess",
                "topic": "audit",
                "thread_id": "t-audit",
                "expect_reply": False,
                "text": "Дякую, все зберегла. Гарного сну!",
            },
            wake_async=False,
        )
        assert r_fyi["ok"] is True and r_fyi["woke"] is False
        assert w.store.query_one("SELECT wake_requested_at FROM beings WHERE id = 'primary'")["wake_requested_at"] is None
        row_fyi = w.store.query_one("SELECT content FROM messages WHERE id = ?", (r_fyi["message_id"],))
        assert "FYI / closing note — no reply expected" in row_fyi["content"]

        # External peer (e.g. Hermes) omitting expect_reply & thread_id:
        # Turn 1: substantive -> wakes
        r1 = w.federation.receive_inbox({"from_instance": "Hermes-VPS", "text": "Finished backup check, 12GB free."}, wake_async=False)
        assert r1["ok"] and r1["turn"] == 1 and r1["woke"] is True and r1["inferred_closing"] is False
        with w.store.tx() as c:
            c.execute("UPDATE beings SET wake_requested_at = NULL WHERE id = 'primary'")

        # Turn 2: brief thank-you without expect_reply -> adds closing hint
        r2 = w.federation.receive_inbox({"from_instance": "Hermes-VPS", "text": "Happy to help, thanks!"}, wake_async=False)
        assert r2["ok"] and r2["turn"] == 2 and r2["inferred_closing"] is True
        row2 = w.store.query_one("SELECT content FROM messages WHERE id = ?", (r2["message_id"],))
        assert "brief acknowledgement/closing" in row2["content"]
        with w.store.tx() as c:
            c.execute("UPDATE beings SET wake_requested_at = NULL WHERE id = 'primary'")

        # Turn 3: another brief closing without expect_reply -> does NOT wake sleeping Mica!
        r3 = w.federation.receive_inbox({"from_instance": "Hermes-VPS", "text": "До зв'язку!"}, wake_async=False)
        assert r3["ok"] and r3["turn"] == 3 and r3["inferred_closing"] is True and r3["woke"] is False
        assert w.store.query_one("SELECT wake_requested_at FROM beings WHERE id = 'primary'")["wake_requested_at"] is None

        # Turns 4..6: unlimited rate limit works cleanly, and turn 6 emits deep-thread reminder
        for i in range(4, 7):
            ri = w.federation.receive_inbox({"from_instance": "Hermes-VPS", "text": f"New technical detail #{i}?"}, wake_async=False)
            assert ri["ok"] and ri["turn"] == i and ri["woke"] is True
        row6 = w.store.query_one("SELECT content FROM messages WHERE id = ?", (ri["message_id"],))
        assert "exchange #6" in row6["content"] and "expect_reply=false" in row6["content"]

        # Local message_being(expect_reply=False) also stores quietly without waking Beta!
        with w.store.tx() as c:
            c.execute("UPDATE beings SET wake_requested_at = NULL WHERE id = ?", (beta["id"],))
        ctx = ToolContext(
            store=w.store, memory=w.memory, being_id="primary", episode_id=1,
            rooms_dir=w.config.rooms_dir, config=w.config,
        )
        out_local = execute_tool(ctx, "message_being", {"to": beta["id"], "text": "Thanks Beta, goodnight!", "expect_reply": False})
        assert "closing/FYI" in out_local
        assert w.store.query_one("SELECT wake_requested_at FROM beings WHERE id = ?", (beta["id"],))["wake_requested_at"] is None
    finally:
        w.close()
