"""Tests for global wake time sense, context-aware mid-episode inbox header, and exit-intent detection.

All test data is synthetic.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from anima.core.charter import build_wake_message
from anima.core.episode import INBOX_HEADER, _format_mid_episode_inbox, detect_exit_intent


def test_last_wake_ended_at_overrides_filtered_last_episode() -> None:
    now = datetime.now(timezone.utc)
    old_ep = {
        "id": 10,
        "started_at": (now - timedelta(hours=14)).isoformat(),
        "ended_at": (now - timedelta(hours=14)).isoformat(),
        "summary": "Old filtered session",
    }
    recent_end = (now - timedelta(seconds=10)).isoformat()
    being = {"id": "primary", "name": "Mira", "state": json.dumps({})}
    msg = build_wake_message(
        being=being,
        trigger="manual",
        unread_messages=[],
        pending_relationships=[],
        recent_memories=[],
        associative_memories=[],
        last_episode=old_ep,
        last_wake_ended_at=recent_end,
        zone=timezone.utc,
    )
    assert "14 hours" not in msg


def test_mid_episode_inbox_header_backward_compat_and_context_label() -> None:
    rows = [{"sender_type": "creator", "created_at": datetime.now(timezone.utc).isoformat(), "channel": "web", "content": "Quick check"}]
    default_txt = _format_mid_episode_inbox(rows, timezone.utc)
    assert default_txt.startswith(INBOX_HEADER)

    work_txt = _format_mid_episode_inbox(rows, timezone.utc, context_label="work")
    assert work_txt.startswith("(Work) New message(s) arrived from the creator while you are working")
    assert "continue your current task" in work_txt


def test_exit_intent_detection() -> None:
    assert detect_exit_intent([{"role": "assistant", "text": "Sure, I will check that."}])["should_exit"] is False
    assert detect_exit_intent([{"role": "assistant", "text": "I'm leaving now, talk later."}])["explicit_exit"] is True
    assert detect_exit_intent([{"role": "assistant", "text": "Goodbye, do you have any more questions?"}])["double_farewell"] is False

    double_fw = [
        {"role": "assistant", "text": "Goodbye for now."},
        {"role": "assistant", "text": "Take care, see you soon."},
    ]
    assert detect_exit_intent(double_fw)["double_farewell"] is True

    interrupted = [
        {"role": "assistant", "text": "Goodbye for now."},
        {"role": "user", "text": "Wait, one more thing!"},
        {"role": "assistant", "text": "Take care, see you soon."},
    ]
    assert detect_exit_intent(interrupted)["double_farewell"] is False
