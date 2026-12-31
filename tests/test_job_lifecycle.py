"""Delegate through the actual tools with isolated local workers and no external accounts."""

import json
import os
import sys
import threading
import time

import pytest

from anima.config import Config
from anima.core.tasks import TaskContinuityManager
from anima.core.world import World
from anima.providers.base import Reply
from anima.store import utc_now
from anima.tools.registry import ToolContext, execute_tool
from homes import SILENT

B = "primary"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "empty"))
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "bin"), "/usr/bin", "/bin"]))
    config = Config(home=tmp_path / "home", server_mode=True, cli_agents=["codex"], web_enabled=False, **SILENT)
    config.save()
    world = World(config)
    world.ensure_initialized(primary_name="Mira")
    world.set_paused(True)
    ctx = ToolContext(store=world.store, memory=world.memory, being_id=B, episode_id=None,
                      rooms_dir=config.rooms_dir, config=config, subagents=world.subagents)
    manager = TaskContinuityManager(world.store)
    manager.start_task(B, "Prepare a report", pending_steps=["Check draft"])
    manager.record_episode_outcome(B, 1)
    try:
        yield world, manager, ctx
    finally:
        world.close()


def _job(world, mode="research"):
    with world.store.tx() as c:
        return c.execute(
            "INSERT INTO background_tasks (being_id, goal, mode, status, model, max_steps, started_at) "
            "VALUES (?, 'Verify report', ?, 'running', 'test:mock', 5, ?)", (B, mode, utc_now())
        ).lastrowid


def test_worker_lifetime_only_affects_the_linked_task(home):
    world, tm, ctx = home
    tm.start_task(B, "Prepare a calendar")
    observed = []

    def report(*args, **kwargs):
        observed.append((tm.active_background_jobs_count(B), tm.record_episode_outcome(B, 1),
                         tm.record_episode_outcome(B, 2)))
        return Reply(text="The report is ready.")

    world.router.complete = report
    result = json.loads(execute_tool(ctx, "background_task", {"action": "start", "goal": "Check draft", "parent_task_id": 1}))
    assert result["status"] == "done"
    [(count, waiting, other)] = observed
    assert count == 1 and waiting["waiting_background_job"]
    assert other["task"]["continuation_attempts"] == 1
    assert not tm.get_task(B, 1)["linked_jobs"]
    assert tm.get_task(B, 1)["continuation_attempts"] == 0
    assert tm.get_task(B, 1)["next_action"] == "Check draft"
    assert world.store.query_one("SELECT severity FROM life_signals WHERE category='subagent_done'")["severity"] == "normal"
    assert not world.store.query("SELECT id FROM messages WHERE recipient_type='creator'")


def test_late_manual_link_settles_without_owner_notification(home):
    world, tm, ctx = home
    assert "parent_task_id" in execute_tool(ctx, "background_task", {"action": "start", "goal": "Read notes", "parent_task_id": 88})
    assert not world.subagents.list_tasks()

    def report(*args, **kwargs):
        job = world.subagents.list_tasks()[0]
        tm.link_background_job(B, 1, str(job["id"]))
        return Reply(text="The report is ready.")

    world.router.complete = report
    result = world.subagents.start(being_id=B, goal="Check notes", run_async=False)
    assert result["ok"] and not tm.get_task(B, 1)["linked_jobs"]
    assert not tm.link_background_job(B, 1, str(result["id"]))["ok"]
    assert not world.store.query("SELECT id FROM messages WHERE recipient_type='creator'")


def test_multiple_dependencies_and_colliding_ids(home):
    world, tm, ctx = home
    tm.start_task(B, "Another report")
    for tid, source, jid in ((1, "alpha", "run_x"), (1, "alpha", "run_y"), (2, "beta", "run_x")):
        assert tm.link_background_job(B, tid, jid, source=source)["ok"]
    assert not tm.link_background_job(B, 2, "run_y", source="alpha")["ok"]
    for status in ("running", "", "queued"):
        assert not tm.on_background_job_finalized(B, "run_x", status=status, source="alpha")["ok"]
    assert not tm.on_background_job_finalized(B, "run_x", source="gamma")["ok"]
    assert not tm.on_background_job_finalized("other", "run_x", source="alpha")["ok"]
    assert not tm.on_background_job_finalized(B, "run_x", source="alpha")["resumed_tasks"]
    assert tm.get_task(B, 1)["continuation_attempts"] == 1
    assert "run_x" in tm.get_task(B, 2)["linked_jobs"]
    assert tm.on_background_job_finalized(B, "run_y", source="alpha")["resumed_tasks"][0]["id"] == 1
    args = {"action": "job_finished", "job_id": "run_x", "source": "beta"}
    assert not json.loads(execute_tool(ctx, "task_control", args))["ok"]
    result = json.loads(execute_tool(ctx, "task_control", dict(args, status="completed")))
    assert result["ok"] and not result["emit_owner_notice"]
    assert not world.store.query("SELECT id FROM messages WHERE recipient_type='creator'")


@pytest.mark.parametrize("wait", ["waiting_external", "infra_paused", "cancelled", "completed"])
def test_worker_does_not_override_an_explicit_decision(home, wait):
    world, tm, _ = home
    jid = _job(world)
    assert tm.link_background_job(B, 1, str(jid))["ok"]
    if wait == "waiting_external":
        tm.wait_external(B, 1, waiting_for="Mina", questions=["Where is the draft?"])
    elif wait == "infra_paused":
        tm.pause_infra(B, 1, tool_name="read_page", error_code="timeout")
    elif wait == "cancelled":
        tm.cancel_task(B, 1)
    else:
        tm.complete_task(B, 1, force=True)
    before = tm.get_task(B, 1)
    assert before["status"] == wait
    assert world.subagents.cancel(jid, being_id=B)["ok"]
    after = tm.get_task(B, 1)
    assert not after["linked_jobs"]
    assert all(after[k] == before[k] for k in ("next_action", "status", "continuation_attempts", "external_wait", "infra_block"))


def test_native_cancel_is_scoped_and_rolls_back_with_the_owner_message(home):
    world, tm, _ = home
    job = _job(world)
    jid = str(job)
    assert not tm.link_background_job(B, 1, jid, source="cli_agent")["ok"]
    assert tm.link_background_job(B, 1, jid)["ok"]
    assert not tm.on_background_job_finalized(B, jid, status="completed")["ok"]
    assert not world.subagents.cancel_owner_job(jid, being_id="other")["ok"]
    assert not world.subagents.cancel_owner_job("run_" + jid, being_id=B)["ok"]
    with pytest.raises(RuntimeError):
        with world.store.tx():
            assert world.subagents.cancel_owner_job(jid, being_id=B)["ok"]
            raise RuntimeError("roll back")
    assert world.subagents.get_task(job)["status"] == "running"
    assert jid in tm.get_task(B, 1)["linked_jobs"]
    assert world.subagents.cancel_owner_job(jid, being_id=B)["ok"]
    assert world.subagents.get_task(job)["status"] == "cancelled"
    assert not tm.get_task(B, 1)["linked_jobs"]
    assert len(world.store.query("SELECT id FROM life_signals WHERE category='subagent_cancelled'")) == 1


@pytest.mark.parametrize("finished", [False, True])
def test_orphan_or_legacy_finished_job_is_settled_on_recovery(home, finished):
    world, tm, _ = home
    job = _job(world)
    assert tm.link_background_job(B, 1, str(job))["ok"]
    if finished:
        with world.store.tx() as c:
            c.execute("UPDATE background_tasks SET status='done' WHERE id=?", (job,))
    world.subagents.recover_orphaned_tasks()
    assert world.subagents.get_task(job)["status"] == ("done" if finished else "interrupted")
    assert not tm.get_task(B, 1)["linked_jobs"]
    assert tm.get_task(B, 1)["continuation_attempts"] == 0


def test_duplicate_launch_has_one_parent_and_shutdown_releases_it(home):
    world, tm, _ = home
    tm.start_task(B, "Another report")
    entered, finish = threading.Event(), threading.Event()

    def report(*args, **kwargs):
        entered.set()
        finish.wait(timeout=15)
        return Reply(text="Report ready.")

    world.router.complete = report
    args = dict(being_id=B, goal="Check draft")
    first = world.subagents.start(**args)
    try:
        assert entered.wait(timeout=10)
        assert world.subagents.start(**args, parent_task_id=1)["id"] == first["id"]
        assert world.subagents.start(**args, parent_task_id=1)["id"] == first["id"]
        with pytest.raises(ValueError, match="job_already_linked"):
            world.subagents.start(**args, parent_task_id=2)
        world.subagents.cancel_all(shutdown=True)
        assert not tm.get_task(B, 1)["linked_jobs"]
        assert world.subagents.get_task(first["id"])["status"] == "interrupted"
    finally:
        finish.set()


@pytest.mark.skipif(os.name == "nt", reason="CLI workers require a POSIX host")
@pytest.mark.parametrize("exit_code", [0, 3])
def test_cli_keeper_reports_back_to_the_correct_task(home, tmp_path, exit_code):
    world, tm, ctx = home
    tool = tmp_path / "bin" / "codex"
    tool.parent.mkdir(exist_ok=True)
    tool.write_text(f"#!{sys.executable}\nimport sys\nprint(sys.stdin.read())\nsys.exit({exit_code})\n")
    tool.chmod(0o755)
    result = json.loads(execute_tool(ctx, "cli_agent", {
        "action": "start", "agent": "codex", "goal": "Check draft", "parent_task_id": 1,
    }))
    assert result["ok"]
    deadline = time.monotonic() + 30
    while world.store.kv_get(f"cli_agent:{result['id']}") or world.work_in_progress():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert world.subagents.get_task(result["id"])["status"] == ("done" if not exit_code else "failed")
    task = tm.get_task(B, 1)
    assert task["continuation_attempts"] == 0 and not task["linked_jobs"]
    assert "cli_agent" in task["notes"][-1]
    assert not world.store.query("SELECT id FROM messages WHERE recipient_type='creator'")


def test_external_run_without_explicit_source_never_controls_the_native_queue(home):
    world, tm, _ = home
    job = _job(world)
    reference = "run_abc12345"
    assert tm.link_background_job(B, 1, reference)["ok"]
    assert tm.active_background_jobs_count(B, 1) == 1
    assert tm.active_background_jobs_count(B) == 2
    assert tm.on_background_job_finalized(B, reference)["ok"]
    assert tm.active_background_jobs_count(B, 1) == 0
    assert world.subagents.get_task(job)["status"] == "running"


def test_owner_command_runs_once_on_direct_opted_in_input_only(home):
    world, tm, _ = home
    job = _job(world)
    assert tm.link_background_job(B, 1, str(job))["ok"]
    command = f"Cancel job #{job}."
    world.handle_creator_input(command)
    world.config.task_routing_enabled = True
    world.config.save()
    world.handle_creator_input(command, channel="telegram", owner_text="")
    world.handle_creator_input(command, channel="email")
    world.handle_creator_input("Don't " + command)
    assert world.subagents.get_task(job)["status"] == "running"
    args = {"channel": "web", "seen_keys": ("web_sent:once",)}
    result = world.handle_creator_input(command, **args)
    assert result["task_receipt"]["kind"] == "priority_command"
    assert world.subagents.get_task(job)["status"] == "cancelled"
    assert world.handle_creator_input(command, **args)["duplicate"]
    assert not tm.get_task(B, 1)["linked_jobs"]
    assert len(world.store.query("SELECT id FROM life_signals WHERE category='subagent_cancelled'")) == 1
