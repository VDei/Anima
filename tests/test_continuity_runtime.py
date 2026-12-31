from contextlib import closing
from unittest.mock import Mock, patch

import pytest

from anima.config import Config
from anima.core import episode
from anima.core.tasks import TaskContinuityManager
from anima.core.world import World
from anima.providers.base import Reply, ToolCall
from anima.tools.registry import ToolContext, execute_tool


@pytest.fixture
def home(tmp_path):
    with closing(World(Config(home=tmp_path, user_timezone="UTC", default_model="unsloth:mock",
                              web_enabled=False, quiet_hours_start=0, quiet_hours_end=0))) as world:
        world.ensure_initialized(primary_name="Mira")
        yield world, TaskContinuityManager(world.store)


def wake(world, text, *calls):
    sleep = ("sleep", dict(wake_in_hours=4, summary="Resting."))
    steps = iter(calls)
    prompts = []

    def complete(*args, **kwargs):
        prompts.append(kwargs["messages"][0]["text"])
        name, args = next(steps, sleep)
        return Reply(text="", tool_calls=[ToolCall(id=f"c{len(prompts)}", name=name, arguments=args)])

    world.router.complete = complete
    assert world.handle_creator_input(text, being_id="primary", wake_async=False)["ok"]
    return prompts


def test_only_work_consumes_a_continuation(home):
    world, tasks = home
    tasks.start_task("primary", "Research concerts")
    tasks.start_task("primary", "Write report", pending_steps=["Intro", "Proofread"])
    wake(world, "Intro for task #2", ("task_control", dict(action="update", task_id=2, complete_step="Intro")))
    for question in ("Hello", "What is your name?", "How are you?", "Hi", "What's new?", "Goodbye"):
        wake(world, question)
    assert [t["continuation_attempts"] for t in tasks.list_tasks("primary")] == [0, 0]
    wake(world, "Continue #2", ("task_control", dict(action="work", task_id=2)))
    assert tasks.get_task("primary", 1)["continuation_attempts"] == 0
    repeated = tasks.update_task("primary", 2, complete_step="Intro")
    assert not repeated["made_progress"]
    assert repeated["task"]["continuation_attempts"] == 1
    assert repeated["task"]["next_action"] == "Proofread"


def test_reading_a_number_does_not_pause_work(home):
    world, tasks = home
    ctx = ToolContext(store=world.store, memory=world.memory, being_id="primary", episode_id=None,
                      rooms_dir=world.config.rooms_dir, config=world.config)
    execute_tool(ctx, "write_note", {"title": "Library", "content": "The library has 503 books."})
    assert "503 books" in execute_tool(ctx, "read_note", {"title": "Library"})
    tasks.start_task("primary", "Count books")
    wake(world, "Count books", ("task_control", dict(action="work", task_id=1)), ("read_note", dict(title="Library")))
    assert tasks.get_task("primary", 1)["status"] == "in_progress"
    wake(world, "Check #1", ("task_control", dict(action="work", task_id=1)), ("read_note", dict(title="Room 503")))
    assert tasks.get_task("primary", 1)["status"] == "in_progress"


@pytest.mark.parametrize("final", ["cancel", "complete"])
def test_verify_one_criterion_and_keep_terminal_status(home, final):
    _, tasks = home
    tasks.start_task("primary", "Docs", criteria=["Check docs", "Check docs translation"])
    for value in ("", " ", "Check", "unrelated"):
        assert not tasks.update_task("primary", 1, verify_criterion=value)["ok"]
    assert tasks.update_task("primary", 1, verify_criterion="Check docs")["made_progress"]
    assert not tasks.complete_task("primary", 1)["ok"]
    assert tasks.update_task("primary", 1, verify_criterion="translation")["made_progress"]
    finish, other = tasks.complete_task, tasks.cancel_task
    if final == "cancel":
        finish, other = other, finish
    assert finish("primary", 1)["ok"]
    assert finish("primary", 1)["unchanged"]
    assert not other("primary", 1)["ok"]
    assert not tasks.update_task("primary", 1, note="Later")["ok"]


def test_wait_matches_owner_and_preserves_a_later_decision(home):
    world, tasks = home
    tasks.start_task("primary", "Get budget", pending_steps=["Book"])
    tasks.wait_external("primary", 1, waiting_for="creator", channel="creator", questions=["Budget?"])
    tasks.record_episode_outcome("primary", 1, infra_block=("web_search", "bad_gateway"))
    assert not tasks.resume_external("primary", text="")
    assert not tasks.resume_external("primary", text="budget", sender="creator", channel="internal")
    assert not tasks.resume_external("primary", text="budget", sender="crea", channel="web")
    assert not tasks.resume_external("primary", text="budget task #2", sender="creator", channel="web")
    assert tasks.get_task("primary", 1)["status"] == "waiting_external"
    for text in ("Що із завданням №1?", "Task #1", "I'm still waiting on budget details, please don't proceed."):
        world.handle_creator_input(text, skip_wake=True)
        assert tasks.get_task("primary", 1)["status"] == "waiting_external"
    wake(world, "Task #1 budget is EUR 30")
    assert tasks.get_task("primary", 1)["status"] == "in_progress"
    tasks.wait_external("primary", 1, waiting_for="Alex", channel="mail")
    assert tasks.resume_task("primary", 1)["task"]["next_action"] == "Book"


@pytest.mark.parametrize("case", ["progress", "outage", "work"])
def test_restart_after_sleep_checkpoints_task_outcome(home, case, monkeypatch):
    world, tasks = home
    tasks.start_task("primary", "Build report", pending_steps=["Intro", "Review"])
    tasks.record_episode_outcome("primary", 1)
    calls = [("task_control", dict(action="work", task_id=1))]
    if case == "progress":
        calls.append(("task_control", dict(action="update", task_id=1, complete_step="Intro")))
    if case == "outage":
        original = episode.execute_tool

        def execute(ctx, name, args):
            if name == "read_note":
                return "Error: HTTP 503 Service Unavailable"
            return original(ctx, name, args)

        monkeypatch.setattr(episode, "execute_tool", execute)
        calls.append(("read_note", dict(title="Status")))

    def interrupted(kind, data):
        if kind == "tool_used" and data["tool"] == "sleep":
            raise KeyboardInterrupt

    with patch.object(world, "publish", side_effect=interrupted), pytest.raises(KeyboardInterrupt):
        wake(world, "Finish the report", *calls)
    with closing(World(Config.load(world.config.home))) as reopened:
        reopened.router.complete_with_failover = Mock(side_effect=AssertionError("already asleep"))
        reopened.start_daemon()
        assert reopened.step_once()[0]["ok"]
        task = TaskContinuityManager(reopened.store).get_task("primary", 1)
        assert task["continuation_attempts"] == {"outage": 1, "progress": 0, "work": 2}[case]
        assert task["status"] == ("infra_paused" if case == "outage" else "in_progress")


def test_pending_work_and_sleep_are_replayed_together(home):
    world, tasks = home
    tasks.start_task("primary", "Draft", pending_steps=["Intro", "Review"])
    calls = [
        ToolCall(id="step", name="task_control", arguments=dict(action="update", task_id=1, complete_step="Intro")),
        ToolCall(id="sleep", name="sleep", arguments=dict(summary="Updated", wake_in_hours=2)),
    ]
    world.router.complete = lambda *a, **k: Reply(text="", tool_calls=calls)
    original = episode.execute_tool

    def stop_after_write(ctx, name, args):
        result = original(ctx, name, args)
        if name == "task_control":
            raise KeyboardInterrupt
        return result

    with patch.object(episode, "execute_tool", stop_after_write), pytest.raises(KeyboardInterrupt):
        world.handle_creator_input("Finish #1", wake_async=False)
    assert tasks.get_task("primary", 1)["completed_steps"] == []
    with closing(World(Config.load(world.config.home))) as reopened:
        reopened.router.complete_with_failover = Mock(side_effect=AssertionError("unexpected second call"))
        reopened.start_daemon()
        assert reopened.step_once()[0]["ok"]
        task = TaskContinuityManager(reopened.store).get_task("primary", 1)
        assert task["completed_steps"] == ["Intro"]
        assert task["continuation_attempts"] == 0


def test_numbers_from_other_namespaces_and_generic_verbs_do_not_claim_work(home):
    world, tasks = home
    tasks.start_task("primary", "Write a weekly report")
    for unrelated in ("Write a concert calendar", "Check PR #1", "Update issue #1", "Read message #1"):
        assert tasks.related_task("primary", unrelated) is None
    tasks.wait_external("primary", 1, waiting_for="creator", channel="telegram", questions=["Budget?"])
    world.handle_creator_input("Task #1 budget 30", channel="telegram", owner_text="", skip_wake=True)
    assert tasks.get_task("primary", 1)["status"] == "waiting_external"


def test_progress_replaces_a_pause_hint(home):
    _, tasks = home
    tasks.start_task("primary", "Draft report", pending_steps=["Intro", "Review"])
    tasks.pause_infra("primary", 1, tool_name="read_page", error_code="timeout")
    updated = tasks.update_task("primary", 1, complete_step="Intro")["task"]
    assert updated["status"] == "in_progress"
    assert updated["next_action"] == "Review"


@pytest.mark.parametrize("title,request_text", [
    ("Analyze logs", "Analyze sales"), ("Compare flight prices", "Compare organic tomatoes"),
    ("Fix budget formula", "Fix login problem"), ("Порівняй результати", "Порівняй яблука"),
    ("Zaktualizuj raport", "Zaktualizuj kalendarz"),
])
def test_shared_action_does_not_assign_a_failure(home, title, request_text):
    _, tasks = home
    tasks.start_task("primary", title)
    assert tasks.related_task("primary", request_text) is None
