"""Regression tests for structured task continuity, external waits, infra pauses, and standing guidance.

All tests use synthetic data and local temporary SQLite stores only.
"""

from __future__ import annotations

import json
from pathlib import Path

from anima.config import Config
from anima.core.tasks import TaskContinuityManager, detect_infra_error
from anima.core.world import World
from anima.providers.base import Reply, ToolCall
from anima.store import Store, utc_now
from anima.tools.registry import ToolContext, execute_tool


def _make_store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "anima.db")
    with store.tx() as c:
        c.execute(
            "INSERT INTO beings (id, name, status, created_at, model, identity, state) "
            "VALUES ('primary', 'Mira', 'sleeping', ?, 'test:mock', '{}', '{}')",
            (utc_now(),),
        )
    return store


def test_empty_context_renders_nothing(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)
    assert tm.render_for_context("primary") == ""
    assert not tm.has_active_tasks("primary")


def test_start_deduplicates_by_source_ref_and_active_title(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)

    r1 = tm.start_task("primary", "Prepare release notes", source_ref="msg:101", pending_steps=["Draft summary"])
    assert r1["ok"] and not r1["reused_existing"]
    tid = r1["task"]["id"]

    r2 = tm.start_task("primary", "Different title", source_ref="msg:101")
    assert r2["ok"] and r2["reused_existing"] and r2["task"]["id"] == tid

    r3 = tm.start_task("primary", "prepare release notes")
    assert r3["ok"] and r3["reused_existing"] and r3["task"]["id"] == tid


def test_real_progress_resets_attempts_and_gate_blocks_unverified_complete(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)

    tid = tm.start_task(
        "primary",
        "Verify billing export",
        pending_steps=["Export CSV", "Compare totals"],
        criteria=["Totals match ledger"],
        max_continuations=3,
    )["task"]["id"]

    # Unproductive continuations accumulate attempts
    assert tm.record_episode_outcome("primary", tid, made_progress=False)["task"]["continuation_attempts"] == 1
    assert tm.record_episode_outcome("primary", tid, made_progress=False)["task"]["continuation_attempts"] == 2

    # Completing a step resets continuation_attempts to 0
    upd = tm.update_task("primary", tid, complete_step="Export CSV")
    assert upd["ok"] and upd["made_progress"]
    assert upd["task"]["continuation_attempts"] == 0
    assert upd["task"]["completed_steps"] == ["Export CSV"]
    assert upd["task"]["pending_steps"] == ["Compare totals"]

    # Cannot complete while criterion is unverified
    blocked_done = tm.complete_task("primary", tid, summary="Done early")
    assert not blocked_done["ok"]
    assert blocked_done["error"] == "unverified_criteria"
    assert blocked_done["unverified_criteria"] == ["Totals match ledger"]

    # Verifying the criterion allows clean completion
    v = tm.update_task("primary", tid, verify_criterion="Totals match ledger")
    assert v["ok"] and v["made_progress"]
    ok_done = tm.complete_task("primary", tid, summary="Verified and exported")
    assert ok_done["ok"] and ok_done["task"]["status"] == "completed"


def test_waiting_external_preserves_attempts_and_matches_relevant_replies(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)

    tid = tm.start_task("primary", "Check parser limits with Alex", max_continuations=2)["task"]["id"]
    tm.record_episode_outcome("primary", tid, made_progress=False)

    w = tm.wait_external(
        "primary",
        tid,
        waiting_for="Alex",
        channel="peer_chat",
        topic="CSV parser limits",
        questions=["Max file size?", "UTF-8 handling?"],
        cursor="c100",
    )
    assert w["ok"] and w["task"]["status"] == "waiting_external"
    assert w["task"]["continuation_attempts"] == 1

    # Unproductive episode end does not burn attempts while waiting_external
    out = tm.record_episode_outcome("primary", tid, made_progress=False)
    assert out["unchanged"] and out["task"]["continuation_attempts"] == 1

    # Rendered context preserves pending questions
    rendered = tm.render_for_context("primary")
    assert "WAITING_EXTERNAL:Alex" in rendered
    assert "Max file size?" in rendered
    assert "UTF-8 handling?" in rendered

    # Unrelated chatter from same sender does not wake task
    ignored = tm.resume_external(
        "primary",
        channel="peer_chat",
        sender="Alex",
        text="Coffee break in ten minutes!",
        cursor="c101",
        being_name="Mira",
    )
    assert ignored == []
    assert tm.get_task("primary", tid)["status"] == "waiting_external"

    # Duplicate cursor does not re-resume
    dup = tm.resume_external(
        "primary",
        channel="peer_chat",
        sender="Alex",
        text="CSV parser supports 50MB UTF-8 files.",
        cursor="c100",
        being_name="Mira",
    )
    assert dup == []

    # Relevant reply atomically resumes task and resets attempts
    resumed = tm.resume_external(
        "primary",
        channel="peer_chat",
        sender="Alex",
        text="CSV parser supports 50MB UTF-8 files.",
        cursor="c102",
        being_name="Mira",
    )
    assert len(resumed) == 1 and resumed[0]["id"] == tid
    assert resumed[0]["status"] == "in_progress"
    assert resumed[0]["continuation_attempts"] == 0
    # Pending questions stay available on the resumed task record
    assert resumed[0]["external_wait"]["questions"] == ["Max file size?", "UTF-8 handling?"]


def test_infra_block_detection_and_budget_preservation(tmp_path: Path) -> None:
    assert detect_infra_error("HTTP 502 Bad Gateway") == "bad_gateway"
    assert detect_infra_error("HTTP 503 Service Unavailable") == "service_unavailable"
    assert detect_infra_error("HTTP 504 Gateway Timeout") == "gateway_timeout"
    assert detect_infra_error("Connection refused by upstream host") == "connection_refused"
    assert detect_infra_error("Read timeout waiting for worker") == "timeout"

    # Non-infra errors must not trigger automatic infra pause
    assert detect_infra_error("HTTP 404 Not Found") == ""
    assert detect_infra_error("Invalid argument: missing path") == ""
    assert detect_infra_error("HTTP 403 Forbidden") == ""

    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)
    tid = tm.start_task("primary", "Fetch remote report", max_continuations=2)["task"]["id"]
    tm.record_episode_outcome("primary", tid, made_progress=False)

    paused = tm.record_episode_outcome("primary", tid, infra_block=("web_fetch", "bad_gateway"))
    assert paused["infra_paused"]
    assert paused["task"]["status"] == "infra_paused"
    assert paused["task"]["continuation_attempts"] == 1  # Preserved!

    rendered = tm.render_for_context("primary")
    assert "INFRA_PAUSED:web_fetch" in rendered
    assert "retry budget preserved" in rendered

    resumed = tm.resume_task("primary", tid, next_action="Retry remote report fetch")
    assert resumed["ok"] and resumed["task"]["status"] == "in_progress"
    assert resumed["task"]["continuation_attempts"] == 0


def test_active_background_task_preserves_retry_budget(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)
    tid = tm.start_task("primary", "Analyze dataset", max_continuations=1)["task"]["id"]

    with store.tx() as c:
        c.execute(
            "INSERT INTO background_tasks (being_id, goal, mode, status, model, max_steps, started_at) "
            "VALUES ('primary', 'Run analysis script', 'subagent', 'running', 'test:mock', 5, ?)",
            (utc_now(),),
        )

    out = tm.record_episode_outcome("primary", tid, made_progress=False)
    assert out["waiting_background_job"] is True
    assert out["task"]["status"] == "in_progress"
    assert out["task"]["continuation_attempts"] == 0

    # Once background job finishes, unproductive retries can exceed limit and block
    with store.tx() as c:
        c.execute("UPDATE background_tasks SET status = 'done' WHERE being_id = 'primary'")
    assert tm.record_episode_outcome("primary", tid, made_progress=False)["task"]["continuation_attempts"] == 1
    blocked = tm.record_episode_outcome("primary", tid, made_progress=False)
    assert blocked["blocked"] is True
    assert blocked["task"]["status"] == "blocked"
    assert blocked["task"]["blocked_reason"] == "max_continuations_exceeded:1"


def test_standing_guidance_persists_independently_of_tasks(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)

    saved = tm.save_guidance("primary", "Verify First", "Always verify output files before declaring a task done.")
    assert saved["ok"] and saved["guidance"]["key"] == "verify-first"

    # Renders even with zero active tasks
    rendered = tm.render_for_context("primary")
    assert "## Standing Guidance" in rendered
    assert "[verify-first] Always verify output files before declaring a task done." in rendered
    assert "## Active Tasks" not in rendered

    removed = tm.remove_guidance("primary", "verify-first")
    assert removed["ok"]
    assert tm.render_for_context("primary") == ""


def test_task_control_tool_roundtrip(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path, user_timezone="UTC", default_model="unsloth:mock")
    world = World(cfg)
    try:
        primary = world.ensure_initialized(primary_name="Mira")
        ctx = ToolContext(
            store=world.store,
            memory=world.memory,
            config=world.config,
            being_id=primary["id"],
            episode_id=None,
            rooms_dir=tmp_path / "rooms",
        )
        started = json.loads(execute_tool(ctx, "task_control", {
            "action": "start",
            "title": "Draft quarterly note",
            "pending_steps": ["Outline sections"],
            "criteria": ["Reviewed numbers"],
        }))
        assert started["ok"]
        tid = started["task"]["id"]

        listed = json.loads(execute_tool(ctx, "task_control", {"action": "list"}))
        assert listed["ok"] and len(listed["tasks"]) == 1

        fail_done = json.loads(execute_tool(ctx, "task_control", {"action": "complete", "task_id": tid}))
        assert not fail_done["ok"] and fail_done["error"] == "unverified_criteria"

        upd = json.loads(execute_tool(ctx, "task_control", {
            "action": "update",
            "task_id": tid,
            "complete_step": "Outline sections",
            "verify_criterion": "Reviewed numbers",
        }))
        assert upd["ok"] and upd["made_progress"]

        ok_done = json.loads(execute_tool(ctx, "task_control", {"action": "complete", "task_id": tid, "summary": "All set"}))
        assert ok_done["ok"] and ok_done["task"]["status"] == "completed"

        gsave = json.loads(execute_tool(ctx, "task_control", {
            "action": "guidance_save",
            "key": "brief-updates",
            "text": "Send concise progress notes on long tasks.",
        }))
        assert gsave["ok"]
        glist = json.loads(execute_tool(ctx, "task_control", {"action": "guidance_list"}))
        assert len(glist["guidance"]) == 1
    finally:
        world.close()


def test_episode_injects_task_context_and_pauses_on_infra_error(tmp_path: Path) -> None:
    cfg = Config(home=tmp_path, user_timezone="UTC", default_model="unsloth:mock", web_enabled=False)
    world = World(cfg)
    try:
        primary = world.ensure_initialized(primary_name="Mira")
        tm = TaskContinuityManager(world.store)
        tm.save_guidance(primary["id"], "concise-mode", "Keep replies short while working.")
        tid = tm.start_task(
            primary["id"],
            "Check remote service status",
            pending_steps=["Inspect note"],
            criteria=["Verified status"],
        )["task"]["id"]
        tm.record_episode_outcome(primary["id"], tid, made_progress=False)  # attempts = 1

        seen_user_prompts: list[str] = []

        def fake_complete(*args, **kwargs):
            msgs = kwargs.get("messages") or []
            if msgs:
                seen_user_prompts.append(str(msgs[0].get("text") or ""))
            if len(seen_user_prompts) == 1:
                return Reply(
                    text="Trying read_note first.",
                    tool_calls=[ToolCall(id="c1", name="read_note", arguments={"title": "nonexistent"})],
                )
            return Reply(
                text="Paused on outage.",
                tool_calls=[ToolCall(id="c2", name="sleep", arguments={"summary": "Waiting for service", "wake_in_hours": 1})],
            )

        # Monkeypatch execute_tool to simulate a transient 503 outage once
        import anima.core.episode as ep_mod

        orig_exec = ep_mod.execute_tool

        def patched_exec(ctx, name, args):
            if name == "read_note":
                return "Error: HTTP 503 Service Unavailable"
            return orig_exec(ctx, name, args)

        ep_mod.execute_tool = patched_exec
        try:
            world.router.complete = fake_complete  # type: ignore[method-assign]
            res = world.handle_creator_input("Status check please", being_id=primary["id"], wake_async=False)
            assert res["ok"]
        finally:
            ep_mod.execute_tool = orig_exec

        assert any("## Standing Guidance" in p and "## Active Tasks" in p for p in seen_user_prompts)
        after = tm.get_task(primary["id"], tid)
        assert after["status"] == "infra_paused"
        assert after["continuation_attempts"] == 1  # Preserved!
        assert after["infra_block"]["error_code"] == "service_unavailable"
    finally:
        world.close()
