"""Tests for Server Mode (run_shell, self_code automatic rollback, default ON, disabled override)."""

from __future__ import annotations

from pathlib import Path

from anima.config import Config
from anima.tools.registry import available_tools
from anima.tools.server import run_shell_command, self_code_action


def test_server_mode_defaults_and_tool_gating(tmp_path: Path) -> None:
    cfg_default = Config(home=tmp_path)
    assert cfg_default.server_mode is True
    names_on = {t["name"] for t in available_tools(cfg_default)}
    assert "run_shell" in names_on
    assert "self_code" in names_on

    cfg_off = Config(home=tmp_path, server_mode=False)
    names_off = {t["name"] for t in available_tools(cfg_off)}
    assert "run_shell" not in names_off
    assert "self_code" not in names_off


def test_run_shell_and_db_self_preservation(tmp_path: Path) -> None:
    room = tmp_path / "room"
    res = run_shell_command("echo hello-server", home=tmp_path, default_cwd=room)
    assert res["ok"] is True
    assert "hello-server" in res["stdout"]

    # Must refuse deleting her own memory database
    blocked = run_shell_command("rm -f anima.db", home=tmp_path, default_cwd=room)
    assert blocked["ok"] is False
    assert "do not harm yourself" in blocked["error"].lower()


def test_self_code_automatic_rollback_on_syntax_error(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    (fake_repo / "anima").mkdir(parents=True)
    target = fake_repo / "anima" / "sample.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")

    cfg = Config(home=tmp_path / "home", server_mode=True, self_repo_path=str(fake_repo))

    # Valid edit succeeds
    self_code_action(cfg, "primary", action="read", path="anima/sample.py")
    ok = self_code_action(cfg, "primary", action="write", path="anima/sample.py", content="VALUE = 2\n", reason="bump value")
    assert ok["ok"] is True
    assert target.read_text(encoding="utf-8") == "VALUE = 2\n"

    # Broken Python syntax triggers automatic rollback
    bad = self_code_action(cfg, "primary", action="write", path="anima/sample.py", content="def broken(:\n", reason="oops")
    assert bad["ok"] is False
    assert bad.get("rolled_back") is True
    # Original working code is preserved intact
    assert target.read_text(encoding="utf-8") == "VALUE = 2\n"
