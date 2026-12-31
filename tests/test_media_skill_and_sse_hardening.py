"""Tests for Unicode filename header safety, skill path traversal guard, and content-free SSE telemetry.

All test data is synthetic.
"""

from __future__ import annotations

import os
from pathlib import Path

from anima.providers.chatgpt import SSETelemetry
from anima.tools.documents import encode_rfc5987_header_value, safe_unicode_filename, validate_media_extension
from anima.tools.skills import is_skill_path, skill_body_sha256


def test_unicode_filename_and_latin1_header_safety() -> None:
    assert safe_unicode_filename("../../escape/звіт_проба.wav") == "звіт_проба.wav"
    assert safe_unicode_filename("a<b>c:d.mp3") == "a_b_c_d.mp3"

    header = encode_rfc5987_header_value("тест_кирилиця_чек.wav", prefix="media:")
    header.encode("latin-1")  # Must never raise UnicodeEncodeError
    assert "тест" not in header

    ok_wav, ext_wav = validate_media_extension("sample.wav")
    assert ok_wav is True and ext_wav == ".wav"
    ok_exe, ext_exe = validate_media_extension("payload.exe")
    assert ok_exe is False and ext_exe == ".exe"


def test_skill_path_guard_and_symlink_containment(tmp_path: Path) -> None:
    room = tmp_path / "room"
    (room / "skills").mkdir(parents=True)
    (room / ".versions" / "skills").mkdir(parents=True)
    (room / "notes").mkdir(parents=True)
    target = room / "skills" / "demo.md"
    target.write_text("# demo\n", encoding="utf-8")
    alias = room / "notes" / "alias.md"
    os.symlink(target, alias)

    blocked_paths = [
        "skills/demo.md",
        "./skills/demo.md",
        "notes/../skills/demo.md",
        "room/skills/demo.md",
        "room//skills/demo.md",
        "skills\\demo.md",
        "SKILLS/demo.md",
        ".versions/skills/demo.1.md",
        "notes/../.versions/skills/demo.1.md",
        "notes/alias.md",
    ]
    for p in blocked_paths:
        assert is_skill_path(p, room_root=room) is True, f"Expected blocked: {p}"

    assert is_skill_path("notes/normal.md", room_root=room) is False
    assert is_skill_path("drafts/summary.txt", room_root=room) is False
    assert skill_body_sha256("hello") == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"


def test_content_free_sse_telemetry() -> None:
    tel = SSETelemetry()
    secret_like = "synthetic-phrase-never-exposed"
    tel.record_event("response.output_text.delta")
    tel.record_delta("text", secret_like)
    tel.record_delta("text", secret_like)
    tel.record_delta("text", "different-chunk")
    snap = tel.snapshot()
    assert snap["frames"] == 1
    assert snap["unique_deltas"] == 2
    assert snap["repeat_deltas"] == 1
    assert snap["max_consec_repeat"] == 2
    assert secret_like not in str(snap)
