"""Tests for delegated job continuity, quiet technical notices, and IdempotencyLedger.

All test data is synthetic.
"""

from __future__ import annotations

from pathlib import Path

from anima.core.tasks import IdempotencyLedger, TaskContinuityManager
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


def test_linked_delegated_job_preserves_attempts_and_resumes_exact_task(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    tm = TaskContinuityManager(store)

    t1 = tm.start_task("primary", "Build report", max_continuations=2)["task"]
    t2 = tm.start_task("primary", "Unrelated task", max_continuations=2)["task"]
    tm.record_episode_outcome("primary", t1["id"], made_progress=False)  # attempts = 1

    linked = tm.link_background_job("primary", t1["id"], "run_9988aabb", source="worker", label="Render PDF")
    assert linked["ok"] and "run_9988aabb" in linked["task"]["linked_jobs"]

    # Waiting on the linked delegated job does not burn retry budget
    for _ in range(3):
        out = tm.record_episode_outcome("primary", t1["id"], made_progress=False)
        assert out["waiting_background_job"] is True
        assert out["task"]["continuation_attempts"] == 1

    # Finishing job atomically resumes t1 with reset attempts & quiet default notice policy
    fin = tm.on_background_job_finalized(
        "primary",
        "run_9988aabb",
        status="completed",
        source="worker",
        summary="PDF generated",
    )
    assert fin["ok"] and fin["emit_owner_notice"] is False
    assert [t["id"] for t in fin["resumed_tasks"]] == [t1["id"]]

    t1_after = tm.get_task("primary", t1["id"])
    assert t1_after["status"] == "in_progress"
    assert t1_after["continuation_attempts"] == 0
    assert t1_after["linked_jobs"] == {}
    assert tm.get_task("primary", t2["id"])["status"] == "in_progress"


def test_idempotency_ledger_replay_and_conflict(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    ledger = IdempotencyLedger(store, namespace="delegate")

    r1 = ledger.check_or_record("k-1", {"cmd": "build", "target": "v1"}, response={"run_id": "run_1"})
    assert r1["ok"] and r1["status"] == "recorded" and r1["idempotency_replayed"] is False

    # Same key + same payload (even with different key order) -> replay
    r2 = ledger.check_or_record("k-1", {"target": "v1", "cmd": "build"}, response={"run_id": "run_2"})
    assert r2["ok"] and r2["status"] == "replayed" and r2["idempotency_replayed"] is True
    assert r2["response"] == {"run_id": "run_1"}

    # Same key + different payload -> HTTP 409 conflict
    r3 = ledger.check_or_record("k-1", {"cmd": "build", "target": "v2"}, response={"run_id": "run_3"})
    assert not r3["ok"] and r3["status"] == "conflict" and r3["http_status"] == 409

    # New key -> recorded fresh
    r4 = ledger.check_or_record("k-2", {"cmd": "build", "target": "v2"}, response={"run_id": "run_4"})
    assert r4["ok"] and r4["status"] == "recorded" and r4["response"] == {"run_id": "run_4"}
