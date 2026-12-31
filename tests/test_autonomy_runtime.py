"""Cross the web handler, inbox, model tools, scheduler and saved state without live services."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json

import pytest

from anima.config import Config
from anima.core.episode import VISUAL_OBSERVATION, _inspected_message_image_ids, _last_wake_end
from anima.core.scheduled_events import ScheduledEventManager
from anima.core.tasks import TaskContinuityManager, parse_priority_command, select_best_active_task
from anima.core.world import World
from anima.providers.base import Reply, ToolCall
from anima.store import utc_now
from anima.tools.registry import ToolContext, execute_tool
from anima.web.server import _make_handler

B = "primary"


@pytest.fixture
def home(tmp_path):
    with closing(World(Config(home=tmp_path, user_timezone="UTC", default_model="unsloth:mock",
                              web_enabled=False, quiet_hours_start=0, quiet_hours_end=0))) as world:
        world.ensure_initialized(primary_name="Mira")
        world.set_paused(True)
        yield world, TaskContinuityManager(world.store)


def post(world, data, *, key=None, path="/api/message"):
    request = object.__new__(_make_handler(world, None))
    request.path = path
    request.headers = {"Idempotency-Key": key} if key else {}
    request._check_csrf = lambda: (True, 200, "")
    request._read_json = lambda: (data, 200, "")
    results = []
    request._send_json = lambda data, status=200: results.append((status, data))
    request.do_POST()
    return results[0]


def control(world, action, **args):
    ctx = ToolContext(store=world.store, memory=world.memory, being_id=B, episode_id=None,
                      rooms_dir=world.config.rooms_dir, config=world.config)
    return json.loads(execute_tool(ctx, "task_control", {"action": action, **args}))


def sleep(*_, **kwargs):
    return Reply(text="", tool_calls=[ToolCall(id="sleep", name="sleep", arguments=dict(
        summary="Quiet.", wake_in_hours=4,
    ))])


@pytest.mark.parametrize("flag", ["task_routing_enabled", "dream_hygiene_enabled"])
def test_settings_are_saved_even_if_only_one_changes(home, flag):
    w, _ = home
    assert not getattr(Config.load(w.config.home), flag)
    for value in (True, False):
        assert post(w, {flag: value}, path="/api/settings")[0] == 200
        assert getattr(Config.load(w.config.home), flag) is value


def test_canonical_replay_and_conflict_under_concurrent_delivery(home):
    world, tasks = home
    assert post(world, {"text": "Build an app."})[0] == 200
    assert not tasks.list_tasks(B)
    post(world, {"task_routing_enabled": True}, path="/api/settings")
    data = {"text": "Підготуй звіт про продажі.", "being_id": B}
    key = "test-message-9182"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda d: post(world, d, key=key), (data, dict(reversed(list(data.items()))))))
    assert [r[0] for r in results] == [200, 200]
    assert len({r[1]["message_id"] for r in results}) == 1
    assert sum(bool(r[1].get("idempotency_replayed")) for r in results) == 1
    assert all(r[1]["task_receipt"]["kind"] == "new_task" for r in results)
    assert post(world, {"text": "Build a different report."}, key=key)[0] == 409
    assert len(tasks.list_tasks(B)) == 1
    assert len(world.store.query("SELECT id FROM messages WHERE sender_type='creator'")) == 2
    assert key not in str(world.store.kv_get("idempotency_ledger:web-message"))


@pytest.mark.parametrize("text", ["Don't cancel run_abc12345", "Can I cancel run_abc12345?",
                                   "Що робить «зупини run_abc12345»?", "Nie anuluj run_abc12345.",
                                   "Cancel job 1 or job 2", "Stop #4", "Скасуй запуск 12?"])
def test_cancel_requires_unambiguous_imperative(text):
    assert parse_priority_command(text) is None


def test_route_only_the_requested_task(home):
    world, tasks = home
    tasks.start_task(B, "Prepare weekly report")
    tasks.start_task(B, "Reconcile accounts")
    tasks.wait_external(B, 1, waiting_for="Lena", channel="mail", questions=["Currency?"])
    for text in ("#2 add a table", "Завдання №2, додай таблицю"):
        assert select_best_active_task(tasks.list_tasks(B), text)[0]["id"] == 2
    assert tasks.process_owner_message(B, message_id=1, text="Add a table to task #99 for weekly report")["kind"] == "unresolved_reference"
    assert tasks.process_owner_message(B, message_id=2, text="Update task #1 and add a table")["task"]["status"] == "waiting_external"
    new = tasks.process_owner_message(B, message_id=3, text="Prepare holiday itinerary", previous_being_message="Do you need a weekly report?")
    assert new["kind"] == "new_task" and new["task"]["id"] == 3
    tasks.wait_external(B, 2, waiting_for="Owner", channel="creator", questions=["Approve?"])
    post(world, {"task_routing_enabled": True}, path="/api/settings")
    with world.store.tx() as c:
        c.execute("INSERT INTO messages(sender_type,sender_id,recipient_type,recipient_id,content,channel,created_at) "
                  "VALUES ('being',?,'creator','creator','Approve task #2?', 'web', ?)", (B, utc_now()))
    assert post(world, {"text": "Так"})[1]["task_receipt"]["kind"] == "reply"
    assert tasks.get_task(B, 2)["status"] == "in_progress"
    assert tasks.get_task(B, 1)["status"] == "waiting_external"


def test_recovery_uses_the_actual_inbox_and_defaults_to_preview(home):
    world, tasks = home
    tasks.save_guidance(B, "test-rule", "Keep headings short.")
    world.router.complete = sleep
    world.set_paused(False)
    request = "Prepare the archived report for manager 582."
    assert world.handle_creator_input(request, wake_async=False)["ok"]
    eid = world.store.query_one("SELECT MAX(id) AS id FROM episodes WHERE trigger!='dream'")["id"]
    args = {"episode_id": eid, "title": "Recovered report"}
    assert control(world, "recover", **args)["preview"] == request
    assert not tasks.list_tasks(B)
    result = control(world, "recover", **args, apply=True)
    assert result["task"]["spec"] == request and not result["receipt_verified"]
    assert control(world, "recover", **args, apply=True)["reused_existing"]


def test_event_changes_real_wake_and_stays_out_of_other_residents(home):
    world, _ = home
    now = datetime.now(timezone.utc).replace(microsecond=0)
    target = now + timedelta(minutes=30)
    assert control(world, "event_set", title="Review", event_id="meeting", starts_at=target.isoformat(), lead_minutes=10)["ok"]
    assert control(world, "event_list")["events"][0]["id"] == "meeting"
    assert not ScheduledEventManager(world.store).list_events("other")
    world.set_paused(False)
    world.router.complete = sleep
    assert world.handle_creator_input("Hi", wake_async=False)["episode"]["ok"]
    assert world.get_being()["next_wake_at"] == (target - timedelta(minutes=10)).isoformat()
    assert "Scheduled events" in world.store.query_one("SELECT messages FROM episodes ORDER BY id DESC LIMIT 1")["messages"]
    assert control(world, "event_cancel", event_id="meeting")["ok"]
    assert not control(world, "event_list")["events"]


def test_quiet_checks_are_bounded_beyond_the_prompt_limit(home):
    world, _ = home
    manager = ScheduledEventManager(world.store)
    now = datetime.now(timezone.utc)
    for index in range(13):
        manager.upsert_event(B, str(index), title="Meeting", starts_at=(now + timedelta(minutes=10 + index)).isoformat(), lead_minutes=30)
    world.set_paused(False)
    world.router.complete = sleep
    for _ in range(3):
        assert world.wake_being(B, "schedule")["ok"]
        assert datetime.fromisoformat(world.get_being()["next_wake_at"]) > now + timedelta(minutes=8)
    assert all(e["quiet_checks"] == 2 for e in manager.list_events(B))
    assert world.being_overview(B)["being"]["display_status"] == "event_waiting"


def test_only_successfully_inspected_images_suppress_hints_and_time_includes_failed_wake(home):
    world, _ = home
    turns = []
    for mid in (17, 18, 19):
        turns += [{"role": "assistant", "tool_calls": [{"id": str(mid), "name": "view_message_image", "arguments": {"message_id": mid}}]},
                  {"role": "tool", "tool_call_id": str(mid), "failed": mid == 17, "content": "result"}]
        turns += [{"role": "user", "text": VISUAL_OBSERVATION + (" (image removed)" if mid == 19 else "")},
                  {"role": "assistant", "text": "OK"}]
    with world.store.tx() as c:
        c.execute("INSERT INTO episodes(being_id,trigger,status,started_at,ended_at,model,system_prompt,messages,steps) "
                  "VALUES (?, 'creator', 'failed', ?, ?, 'test:mock', '', ?, 0)", (B, utc_now(), utc_now(), json.dumps(turns)))
    assert _inspected_message_image_ids(world.store, B) == {18}
    assert _last_wake_end(world.store, B)


@pytest.mark.parametrize("text", ["Start a new task: prepare budget sheet.", "Нове завдання: створи календар концертів.",
                                   "Nowe zadanie: przygotuj budżet."])
def test_explicit_new_task_in_each_language(home, text):
    world, tasks = home
    post(world, {"task_routing_enabled": True}, path="/api/settings")
    assert post(world, {"text": text})[1]["task_receipt"]["kind"] == "new_task"
    for other in ("What did you write about task #1?", "Don't update task #1, please."):
        post(world, {"text": other})
    assert not tasks.get_task(B, 1)["pending_steps"]


def test_an_amendment_matches_only_one_wait(home):
    world, tasks = home
    post(world, {"task_routing_enabled": True}, path="/api/settings")
    for title in ("Design dashboard budget", "Prepare travel budget"):
        tid = tasks.start_task(B, title)["task"]["id"]
        tasks.wait_external(B, tid, waiting_for="creator", channel="web", questions=["Budget?"])
    post(world, {"text": "Add budget chart to dashboard"})
    assert tasks.get_task(B, 2)["status"] == "waiting_external"


def test_revised_lead_ignores_outdated_check(home):
    world, _ = home
    now = datetime.now(timezone.utc)
    manager = ScheduledEventManager(world.store)
    start = now + timedelta(minutes=40)
    manager.upsert_event(B, "review", title="Review", starts_at=start.isoformat(), lead_minutes=60)
    _, due = manager.wake_context(B, now)
    assert due
    manager.upsert_event(B, "review", title="Review", starts_at=start.isoformat(), lead_minutes=10)
    manager.finish_wake(B, (now + timedelta(hours=5)).isoformat(), due, now)
    assert manager.list_events(B)[0]["quiet_checks"] == 0


def test_dream_cannot_evict_ongoing_projects_at_capacity():
    from anima.memory.dreaming import _merge_ongoing_projects

    active = [f"Project {i}" for i in range(8)]
    assert _merge_ongoing_projects(active, ["New project"]) == active


def test_failed_playbook_write_does_not_send_an_old_version(home):
    world, _ = home
    ctx = ToolContext(store=world.store, memory=world.memory, being_id=B, episode_id=None,
                      rooms_dir=world.config.rooms_dir, config=world.config)
    file = world.config.rooms_dir / B / "skills" / "garden.md"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("Old version")
    assert execute_tool(ctx, "room_file", dict(action="write", path="skills/garden.md", content="New version")).startswith("Error:")
    result = execute_tool(ctx, "message_creator", dict(file_path="skills/garden.md", text="New version"))
    assert not result.startswith("Delivered")
    assert not world.store.query("SELECT id FROM messages WHERE sender_type='being'")
