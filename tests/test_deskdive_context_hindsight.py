"""Tests for DeskDive MCP backend, Remote Mac Bridge, FTS5 tool-output offload, and Hindsight Mental Models."""

from __future__ import annotations

import base64
import json
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from anima.config import Config
from anima.core.charter import build_system_prompt
from anima.core.world import World
from anima.memory.dreaming import consolidate_sleep
from anima.providers.base import Reply, ToolCall
from anima.tools.deskdive import DeskDiveMCPClient, RemoteComputerClient, create_bridge_server
from anima.tools.output_buffer import OutputBuffer
from anima.tools.registry import ToolContext, execute_tool

TINY_PNG_B64 = base64.b64encode(
    base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
).decode("ascii")


def test_deskdive_mcp_stdio_protocol(tmp_path: Path) -> None:
    """Verify DeskDiveMCPClient end-to-end against a real stdio JSON-RPC 2.0 subprocess."""
    mock_server = tmp_path / "mock_deskdive.py"
    mock_server.write_text(
        f"""
import json, sys
env = {{"session_id": "s1", "generation_id": 1, "seq": 1, "command_id": "mcp-1", "scene_revision": 1}}
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if rid is None:
        continue
    if method == "initialize":
        out = {{"jsonrpc": "2.0", "id": rid, "result": {{"serverInfo": {{"name": "deskdive", "version": "0.3.0"}}}}}}
    elif method == "tools/call":
        name = req["params"]["name"]
        args = req["params"].get("arguments") or {{}}
        if name == "desktop_observe":
            out = {{
                "jsonrpc": "2.0", "id": rid,
                "result": {{
                    "content": [{{"type": "image", "mimeType": "image/png", "data": "{TINY_PNG_B64}"}}],
                    "structuredContent": {{"envelope": env, "geometry": {{"width": 1440, "height": 900}}}},
                    "isError": False,
                }},
            }}
        elif name == "desktop_act":
            out = {{
                "jsonrpc": "2.0", "id": rid,
                "result": {{
                    "content": [{{"type": "text", "text": "ok"}}],
                    "structuredContent": {{"applied": True, "echo": args}},
                    "isError": False,
                }},
            }}
        else:
            out = {{"jsonrpc": "2.0", "id": rid, "result": {{"structuredContent": {{"state": "stopped"}}, "isError": False}}}}
    else:
        out = {{"jsonrpc": "2.0", "id": rid, "error": {{"code": -32601, "message": "Method not found"}}}}
    sys.stdout.write(json.dumps(out) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    client = DeskDiveMCPClient(command=[sys.executable, str(mock_server)])
    try:
        obs = client.execute_action("screenshot", {})
        assert obs["ok"] is True
        assert obs["backend"] == "deskdive"
        assert obs["image"]["data_b64"] == TINY_PNG_B64
        assert client._last_envelope == {"session_id": "s1", "generation_id": 1, "seq": 1, "command_id": "mcp-1", "scene_revision": 1}

        clk = client.execute_action("click", {"x": 250, "y": 400})
        assert clk["ok"] is True
        echo = clk["data"]["echo"]
        assert echo["action"]["click"]["target"]["point"] == {"x": 250, "y": 400}
        assert echo["envelope"]["session_id"] == "s1"

        op = client.execute_action("open_app", {"app": "Safari"})
        assert op["ok"] is True
        assert op["data"]["echo"]["update"]["semantic_action"]["intent"] == "launch_app"
        assert op["data"]["echo"]["update"]["semantic_action"]["target"] == "Safari"

        hk = client.execute_action("hotkey", {"keys": ["Meta", "c"]})
        assert hk["ok"] is True
        assert hk["data"]["echo"]["action"]["key"]["chord"] == ["Meta", "c"]
    finally:
        client.close()


def test_remote_computer_use_bridge_auth_and_routing(tmp_path: Path) -> None:
    """Verify authenticated Remote Mac Bridge rejects bad tokens and executes approved actions."""

    class FakeExecutor:
        def active_local_backend(self) -> str:
            return "deskdive"

        def execute_local_action(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
            if action == "screenshot":
                return {"ok": True, "backend": "deskdive", "image": {"mime_type": "image/png", "data_b64": TINY_PNG_B64}}
            return {"ok": True, "backend": "deskdive", "action": action, "args": args}

    secret = "super-secret-tailscale-token"
    srv = create_bridge_server(FakeExecutor(), token=secret, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Wrong token rejected with 401
        bad = RemoteComputerClient(f"http://127.0.0.1:{port}", "wrong-token").execute_action("screenshot", {})
        assert bad["ok"] is False and "401" in bad["error"]

        # Token fallback via .env works cleanly without TypeError
        (tmp_path / ".env").write_text(f"COMPUTER_USE_TOKEN={secret}\n", encoding="utf-8")
        cfg_env = Config(home=tmp_path, computer_use_token="")
        assert cfg_env.get_computer_use_token() == secret

        # Valid token via ComputerController requires creator approval first in 'ask' mode
        cfg = Config(
            home=tmp_path,
            computer_use_mode="ask",
            computer_use_remote_url=f"http://127.0.0.1:{port}",
            computer_use_token=secret,
        )
        w = World(cfg)
        try:
            w.ensure_initialized()
            assert w.computer.status()["backend"] == "remote"

            # Blocked before creator approval
            denied = w.computer.execute("primary", "screenshot", {})
            assert denied["ok"] is False and denied.get("needs_approval") is True

            # After creator grants 15m access, remote bridge executes cleanly
            w.computer.grant_access(15, granted_by="telegram")
            ok = w.computer.execute("primary", "screenshot", {})
            assert ok["ok"] is True and ok["remote"] is True
            assert ok["image"]["data_b64"] == TINY_PNG_B64
        finally:
            w.close()

        # Unreachable port fails fast with offline=True
        offline = RemoteComputerClient("http://127.0.0.1:1", secret).execute_action("screenshot", {})
        assert offline["ok"] is False and offline.get("offline") is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_fts5_tool_output_offload_and_inspect(tmp_path: Path) -> None:
    """Verify bulky tool outputs are offloaded to SQLite FTS5 and remain searchable via inspect_output."""
    cfg = Config(home=tmp_path)
    w = World(cfg)
    try:
        w.ensure_initialized()
        buf = OutputBuffer(w.store)

        # Short output passes through untouched
        short = buf.maybe_offload(being_id="primary", episode_id=1, tool_name="read_page", label="short", content="hello world")
        assert short == "hello world"

        # Bulky 10KB output gets offloaded with compact preview
        lines = [f"Line {i}: ordinary archive text filler for testing." for i in range(1, 220)]
        lines[140] = "Line 141: Confirmed Order Marsh Baldon Case 03694 Sheet SU 59 NE verified."
        big_text = "\n".join(lines)
        assert len(big_text) > 8000

        compact = buf.maybe_offload(
            being_id="primary",
            episode_id=1,
            tool_name="read_page",
            label="https://oxfordshire.gov.uk/ppo",
            content=big_text,
        )
        assert len(compact) < 2600
        assert "offloaded to SQLite FTS5 as output #1" in compact

        ctx = ToolContext(
            store=w.store,
            memory=w.memory,
            being_id="primary",
            episode_id=1,
            rooms_dir=cfg.rooms_dir,
            config=cfg,
        )
        listed = execute_tool(ctx, "inspect_output", {"action": "list"})
        assert "#1 [read_page]" in listed

        found_targeted = execute_tool(ctx, "inspect_output", {"action": "search", "output_id": 1, "query": "03694 SU 59"})
        assert "Marsh Baldon Case 03694" in found_targeted

        found_fts = execute_tool(ctx, "inspect_output", {"action": "search", "query": "Marsh Baldon"})
        assert "#1 [read_page" in found_fts

        sliced = execute_tool(ctx, "inspect_output", {"action": "read", "output_id": 1, "offset": 0, "limit": 300})
        assert "Line 1:" in sliced
    finally:
        w.close()


def test_hindsight_mental_models_evolution_and_immutability(tmp_path: Path) -> None:
    """Verify sleep consolidation creates & refines Mental Models, archives immutable history, and injects into prompt."""
    cfg = Config(home=tmp_path, dream_every_episodes=1)
    w = World(cfg)
    try:
        b = w.ensure_initialized()

        def insert_ep(summary: str) -> None:
            with w.store.tx() as c:
                c.execute(
                    "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary, consolidated) "
                    "VALUES (?, 'schedule', 'done', '2026-12-17T10:00:00+00:00', '2026-12-17T10:05:00+00:00', 'mock:m', 'sys', '[]', 2, ?, 0)",
                    (b["id"], summary),
                )

        # Dream 1 -> creates initial Mental Model
        insert_ep("First check of Oxfordshire map archive.")
        w.router.complete = lambda *a, **kw: Reply(
            text=json.dumps({
                "insights": ["Primary sources beat secondary summaries."],
                "focus_threads": ["Oxfordshire footpaths"],
                "mental_models": [{
                    "subject": "Oxfordshire archive",
                    "summary": "Public footpath orders are split between DMMO and PPO lists.",
                    "confidence": 0.75,
                }],
            })
        )  # type: ignore[method-assign]
        row = w.store.query_one("SELECT * FROM beings WHERE id = ?", (b["id"],))
        res1 = consolidate_sleep(w.store, w.memory, w.router, row)
        assert len(res1["mental_models"]) == 1

        # Dream 2 -> refines the same subject; prior version automatically archived into mental_model_history
        insert_ep("Found Confirmed Order 03694 with OS grid reference SU 59 NE.")
        w.router.complete = lambda *a, **kw: Reply(
            text=json.dumps({
                "insights": ["Confirmed orders carry exact OS grid sheet codes."],
                "focus_threads": ["Oxfordshire footpaths"],
                "mental_models": [{
                    "subject": "Oxfordshire archive",
                    "summary": "Confirmed PPO orders live under consultations and include exact OS grid references like SU 59 NE.",
                    "confidence": 0.92,
                }],
            })
        )  # type: ignore[method-assign]
        row = w.store.query_one("SELECT * FROM beings WHERE id = ?", (b["id"],))
        res2 = consolidate_sleep(w.store, w.memory, w.router, row)
        assert res2["consolidated"] == 1

        mms = w.store.query("SELECT * FROM mental_models WHERE being_id = ?", (b["id"],))
        assert len(mms) == 1
        assert mms[0]["evidence_count"] == 2
        assert "SU 59 NE" in mms[0]["summary"]

        hist = w.store.query("SELECT * FROM mental_model_history WHERE model_id = ?", (mms[0]["id"],))
        assert len(hist) == 1
        assert "DMMO and PPO" in hist[0]["summary"]

        # Prompt injection includes Living Mental Models
        prompt = build_system_prompt(row, positions=[], other_beings=[], mental_models=mms)
        assert "## Living Mental Models" in prompt
        assert "Oxfordshire archive" in prompt and "refined 2x" in prompt

        # Structural immutability triggers block deleting mental models or altering history
        with pytest.raises(sqlite3.IntegrityError):
            with w.store.tx() as c:
                c.execute("DELETE FROM mental_models WHERE id = ?", (mms[0]["id"],))
        with pytest.raises(sqlite3.IntegrityError):
            with w.store.tx() as c:
                c.execute("DELETE FROM mental_model_history WHERE id = ?", (hist[0]["id"],))
    finally:
        w.close()


def test_mental_model_no_silent_tail_truncation_caveat_and_recall(tmp_path: Path) -> None:
    """Verify full mental model summaries + caveats survive wake prompt rendering, excess models are listed, and recall finds them."""
    from anima.core.charter import build_system_prompt
    from anima.store import utc_now

    cfg = Config(home=tmp_path)
    w = World(cfg)
    try:
        b = w.ensure_initialized()
        row = w.store.query_one("SELECT * FROM beings WHERE id = ?", (b["id"],))
        now = utc_now()

        # Insert 14 mental models; #1 has a 420-char summary ending in a crucial caveat AND an explicit caveat field
        long_summary = (
            "Спостереження по водяних знаках у зразку C: виміряно інтервали між вертикальними лініями сітки, "
            "попередні виміри дали співвідношення 725/756/709 на центральній ділянці аркуша. "
            "Потрібна обережність із трактуванням дрібної ґратки, бо освітлення на крайніх кадрах дає артефакти. "
            "Контроль D ще не зроблено."
        )
        assert len(long_summary) > 240  # Previously silently truncated here!

        with w.store.tx() as c:
            c.execute(
                "INSERT INTO mental_models(being_id, subject, summary, caveat, confidence, evidence_count, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    b["id"],
                    "Водяні знаки",
                    long_summary,
                    "Контроль D і перевірка laid lines ще відкриті.",
                    0.65,
                    3,
                    now,
                    "2026-12-21T12:14:00+00:00",
                ),
            )
            for idx in range(2, 15):
                c.execute(
                    "INSERT INTO mental_models(being_id, subject, summary, caveat, confidence, evidence_count, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        b["id"],
                        f"Topic #{idx:02d}",
                        f"Summary for topic {idx:02d} with unique marker token_m{idx:02d}.",
                        f"Open check for topic {idx:02d}" if idx == 14 else "",
                        0.75,
                        1,
                        now,
                        f"2026-12-21T12:{14 - idx:02d}:00+00:00",
                    ),
                )

        mms = w.store.query(
            "SELECT * FROM mental_models WHERE being_id = ? ORDER BY updated_at DESC LIMIT 32",
            (b["id"],),
        )
        prompt = build_system_prompt(row, positions=[], other_beings=[], mental_models=mms)

        # 1. Full 300+ char summary AND its ending caveat survive intact (no 240-char chop!)
        assert "Контроль D ще не зроблено." in prompt
        assert "Open check / caveat:* Контроль D і перевірка laid lines ще відкриті." in prompt

        # 2. Models beyond the top-12 rendered cap are NOT silently dropped — their subjects are listed
        assert "Additional mental models stored in memory" in prompt
        assert "Topic #13" in prompt and "Topic #14" in prompt

        # 3. `recall()` retrieves older mental models with full summary and caveat
        hits = w.memory.recall(b["id"], "token_m14 Topic #14")
        mm_hits = [h for h in hits if h.get("source") == "mental_model"]
        assert mm_hits and "token_m14" in mm_hits[0]["text"]
        assert "Open check for topic 14" in mm_hits[0]["text"]

        # 4. Even a genuinely huge 1500-char summary preserves its tail with an explicit truncation marker
        huge = [{"subject": "Huge", "summary": "Start " + ("a" * 1400) + " Crucial tail caveat.", "confidence": 0.7, "evidence_count": 1}]
        huge_prompt = build_system_prompt(row, positions=[], other_beings=[], mental_models=huge)
        assert "Crucial tail caveat." in huge_prompt
        assert "[truncated; use `recall` for full text]" in huge_prompt
    finally:
        w.close()
