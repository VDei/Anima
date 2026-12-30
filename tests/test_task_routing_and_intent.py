"""Tests for multilingual task intent detection, active task routing, priority commands, and archive recovery.

All test data is synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path

from anima.core.tasks import (
    TaskContinuityManager,
    classify_task_intent,
    parse_priority_command,
    select_best_active_task,
)
from anima.store import Store, utc_now


def _make_store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "anima.db")
    with store.tx() as c:
        c.execute(
            "INSERT INTO beings (id, name, status, created_at, model, identity, state) "
            "VALUES ('primary', 'Mira', 'sleeping', ?, 'test:mock', '{}', '{}')",
            (utc_now(),),
        )
    return store


def test_multilingual_intent_classification() -> None:
    # Social & praise must not create tasks
    assert classify_task_intent("Hi!")["is_task"] is False
    assert classify_task_intent("Привіт!")["is_task"] is False
    assert classify_task_intent("Looks great, thank you!")["reason"] == "acceptance_of_result"
    assert classify_task_intent("Чудово, дякую!")["reason"] == "acceptance_of_result"
    assert classify_task_intent("Świetnie, dziękuję!")["reason"] == "acceptance_of_result"

    # Standing guidance separated from finite tasks
    assert classify_task_intent("Always verify outputs before finishing.")["kind"] == "standing_guidance"
    assert classify_task_intent("Завжди перевіряй результат перед завершенням.")["kind"] == "standing_guidance"
    assert classify_task_intent("Zawsze sprawdzaj wyniki przed końcem.")["kind"] == "standing_guidance"

    # Mixed praise + concrete request creates a task from the actionable clause
    mixed = classify_task_intent("Looks great, thanks! Also add a date column to the CSV export.")
    assert mixed["is_task"] is True
    assert "add a date column" in mixed["derived_title"].lower()

    # Ukrainian & Polish actionable requests
    assert classify_task_intent("Онови документацію проєкту.")["is_task"] is True
    assert classify_task_intent("Zaktualizuj raport tygodniowy.")["is_task"] is True

    # Explicit task reference follow-up
    assert classify_task_intent("Task #42 please revise the layout")["reason"] in (
        "actionable_request",
        "explicit_task_followup",
    )


def test_active_task_routing_avoids_lowest_id_hijack(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)

    t1 = tm.start_task("primary", "Consult peer on API schema limits", spec="Discuss parser limits")["task"]
    t2 = tm.start_task("primary", "Design dashboard layout v2", spec="Charts, navigation, color theme, export CSV")["task"]
    tm.wait_external("primary", t2["id"], waiting_for="Owner", channel="creator", topic="dashboard layout v2")

    tasks = tm.list_tasks("primary")
    picked, score, reason = select_best_active_task(
        tasks,
        "Please simplify dashboard v2 navigation and keep the same layout charts.",
        previous_being_message="Dashboard layout v2 is ready for your review!",
    )
    assert picked is not None and picked["id"] == t2["id"]
    assert reason == "matched_active_task" and score > 0

    # Negated new-task cue must NOT force a new task
    picked_neg, _, reason_neg = select_best_active_task(
        tasks,
        "Update dashboard layout v2, this is not a new task.",
    )
    assert picked_neg is not None and picked_neg["id"] == t2["id"]
    assert reason_neg != "explicit_new_task"

    # Explicit new-task cue starts fresh
    picked_new, _, reason_new = select_best_active_task(tasks, "Start a new task: prepare budget sheet.")
    assert picked_new is None and reason_new == "explicit_new_task"

    # Explicit ID always wins
    picked_id, _, reason_id = select_best_active_task(tasks, f"task #{t1['id']} check status")
    assert picked_id is not None and picked_id["id"] == t1["id"]
    assert reason_id == "explicit_task_id"


def test_priority_cancel_command_and_process_owner_message(tmp_path: Path) -> None:
    assert parse_priority_command("Immediately cancel run_abc12345.") == {
        "command": "cancel_job",
        "job_id": "run_abc12345",
        "urgent": True,
    }
    assert parse_priority_command("Негайно скасуй запуск run_deadbeef.") == {
        "command": "cancel_job",
        "job_id": "run_deadbeef",
        "urgent": True,
    }
    assert parse_priority_command("Natychmiast anuluj run_cafe1234.") == {
        "command": "cancel_job",
        "job_id": "run_cafe1234",
        "urgent": True,
    }
    assert parse_priority_command("Thanks for the update!") is None

    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)

    # Unconfirmed cancellation reports failure honestly and creates 0 tasks
    res_fail = tm.process_owner_message(
        "primary",
        message_id=1,
        text="Immediately cancel run_abc12345.",
        cancel_job_fn=lambda _jid: {"ok": False, "error": "upstream_busy"},
    )
    assert res_fail["kind"] == "priority_command" and res_fail["confirmed"] is False
    assert tm.list_tasks("primary") == []

    # Confirmed cancellation
    cancelled = []
    res_ok = tm.process_owner_message(
        "primary",
        message_id=2,
        text="Immediately cancel run_abc12345.",
        cancel_job_fn=lambda jid: (cancelled.append(jid) or {"ok": True}),
    )
    assert res_ok["kind"] == "priority_command" and res_ok["confirmed"] is True
    assert cancelled == ["run_abc12345"]

    # Standing guidance stored separately
    g = tm.process_owner_message("primary", message_id=3, text="Always check tests before replying.")
    assert g["kind"] == "standing_guidance"
    assert tm.list_tasks("primary") == []
    assert len(tm.list_guidance("primary")) == 1

    # Praise creates no task
    p = tm.process_owner_message("primary", message_id=4, text="Looks great, thanks!")
    assert p["kind"] == "acceptance" and p["ack"] == ""
    assert tm.list_tasks("primary") == []

    # Actionable request creates task; follow-up routes to it without duplication
    n1 = tm.process_owner_message("primary", message_id=5, text="Build a weekly summary report.", running_episode=True)
    assert n1["kind"] == "new_task" and "Queued" in n1["ack"]
    n2 = tm.process_owner_message("primary", message_id=6, text="Add charts to the weekly summary report.")
    assert n2["kind"] == "addition" and n2["task"]["id"] == n1["task"]["id"]
    assert len(tm.list_tasks("primary")) == 1


def test_historical_episode_recovery_is_dry_run_by_default(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)
    with store.tx() as c:
        ep_id = int(
            c.execute(
                "INSERT INTO episodes (being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary) "
                "VALUES ('primary', 'creator', 'done', ?, ?, 'test:mock', '', ?, 1, 'Archived')",
                (utc_now(), utc_now(), json.dumps([{"role": "user", "text": "Archive spec: verify CSV export."}])),
            ).lastrowid
        )

    dry = tm.recover_historical_task_from_episode("primary", ep_id, title="Recovered CSV task", apply=False)
    assert dry["ok"] and dry["dry_run"] is True and dry["receipt_verified"] is False
    assert tm.list_tasks("primary") == []

    applied = tm.recover_historical_task_from_episode("primary", ep_id, title="Recovered CSV task", apply=True)
    assert applied["ok"] and applied["dry_run"] is False and applied["receipt_verified"] is False
    assert len(tm.list_tasks("primary")) == 1
    applied2 = tm.recover_historical_task_from_episode("primary", ep_id, title="Recovered CSV task", apply=True)
    assert applied2["reused_existing"] is True
    assert len(tm.list_tasks("primary")) == 1
