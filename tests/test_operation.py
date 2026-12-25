"""What an owner does outside of the page: a config.json written by hand, the background service, the rights of the files."""

import json
import os
import plistlib
import shlex
import stat
import subprocess
import sys
import threading
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from anima import cli, deploy
from anima.config import Config
from anima.core.world import World
from anima.providers.base import Reply, ToolCall
from anima.store import Store
from anima.web.server import create_server

from homes import SILENT


def write_config(home: Path, **settings) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(json.dumps(settings), encoding="utf-8")


@pytest.mark.parametrize("name, value, said", [
    ("quiet_hours_start", "22:30", "quiet_hours_start must be a number"),
    ("life_checkin_min_hours", "18h", "life_checkin_min_hours must be a number"),
    ("ui_port", [8420], "ui_port must be a number"),
    ("calendar_ics_urls", "https://example.org/a.ics", "calendar_ics_urls must be a JSON list"),
    ("email_allowed_senders", "me@example.org", "email_allowed_senders must be a JSON list"),
])
def test_a_slip_in_config_json_is_named_and_nothing_is_lost(tmp_path, name, value, said):
    write_config(tmp_path, server_mode=True)
    running = Config.load(tmp_path)
    write_config(tmp_path, server_mode=True, **{name: value})
    with pytest.raises(ValueError, match=said):
        Config.load(tmp_path)
    before = (tmp_path / "config.json").read_text(encoding="utf-8")
    running.refresh()  # a running home keeps what it has
    assert getattr(running, name) == getattr(Config(home=tmp_path), name)
    result = running.mutate(lambda c: setattr(c, "server_mode", False))
    assert not result["ok"] and said in result["error"]
    assert (tmp_path / "config.json").read_text(encoding="utf-8") == before


def test_numbers_as_text_and_empty_values_are_understood(tmp_path):
    write_config(tmp_path, quiet_hours_start="22", tts_speaking_rate="1.1", federation_listen_port="", calendar_ics_paths="", max_beings=None)
    cfg = Config.load(tmp_path)
    assert (cfg.quiet_hours_start, cfg.tts_speaking_rate) == (22, 1.1)  # and not their text
    saved = cfg.to_dict()
    assert (saved["quiet_hours_start"], saved["tts_speaking_rate"], saved["federation_listen_port"], saved["calendar_ics_paths"],
            saved["max_beings"]) == (22, 1.1, 8427, [], Config(home=tmp_path).max_beings)


@pytest.mark.parametrize("name", ["default_sleep_hours", "dream_every_episodes", "max_steps_per_wake"])
def test_a_number_in_quotes_does_not_stop_the_heartbeat(tmp_path, caplog, name):
    write_config(tmp_path, **{name: "6", "default_model": "openai:main", **SILENT})
    with closing(World(Config.load(tmp_path))) as home:
        home.ensure_initialized()
        home.router.complete_with_failover = Mock(return_value=(Reply(tool_calls=[ToolCall(id="s", name="sleep", arguments={"summary": "Quiet"})]), "openai:main"))
        with home.store.tx() as c:
            c.execute("UPDATE beings SET next_wake_at='2001-01-01T00:00:00+00:00'")
        home.pulse()
        assert home.store.query("SELECT status FROM episodes") == [{"status": "done"}] and "error" not in caplog.text.lower()


@pytest.mark.parametrize("system, fails, said", [
    ("Linux", "daemon-reload", "No medium found"), ("Linux", "restart", "No medium found"), ("Linux", "", ""),
    ("Darwin", "load", "No medium found"), ("Darwin", "list", "No medium found"), ("Darwin", "", ""),
])
def test_the_service_is_reported_as_started_only_when_it_is(tmp_path, monkeypatch, capsys, system, fails, said):
    calls = []

    def run(command, **kwargs):
        calls.append(" ".join(command))
        failed = bool(fails) and fails in command
        return subprocess.CompletedProcess(command, int(failed), "", "Failed to connect to bus: No medium found" if failed else "")

    monkeypatch.setattr(deploy.subprocess, "run", run)
    monkeypatch.setattr(deploy.platform, "system", lambda: system)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    code = cli.main(["--home", str(tmp_path / "home"), "service", "install"])
    out, err = capsys.readouterr()
    assert (code, "Installed and started" in out, said in err) == (int(bool(fails)), not fails, True)
    if system == "Linux" and not fails:
        assert calls[-1] == "systemctl --user restart anima.service"  # one that runs already gets the new file too


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_a_folder_may_have_any_name(tmp_path, monkeypatch, system):
    home = tmp_path / 'Mica & "Me" 100%h $HOME'
    monkeypatch.setattr(deploy.platform, "system", lambda: system)
    monkeypatch.setattr(deploy, "_repo_dir", lambda: tmp_path / "My 50% <Anima>")
    content = deploy.install_service(Config(home=home), dry_run=True)["content"]
    if system == "Darwin":
        job = plistlib.loads(content.encode())
        words, folder, anima_home = job["ProgramArguments"], job["WorkingDirectory"], job["EnvironmentVariables"]["ANIMA_HOME"]
    else:
        lines = dict(line.split("=", 1) for line in content.splitlines() if line.startswith(("ExecStart", "WorkingDirectory", "Environment=\"ANIMA_HOME")))
        words = [word.replace("$$", "$").replace("%%", "%") for word in shlex.split(lines["ExecStart"])]
        folder, anima_home = lines["WorkingDirectory"].replace("%%", "%"), shlex.split(lines["Environment"])[0].replace("%%", "%").removeprefix("ANIMA_HOME=")
    assert words[words.index("--home") + 1] == anima_home == str(home) and folder == str(tmp_path / "My 50% <Anima>")


def test_without_the_page_the_heartbeat_does_not_wait_for_a_waking_either(tmp_path, monkeypatch):
    seen = []

    def pulse(self, *, wait=True):
        seen.append(wait)
        raise KeyboardInterrupt

    monkeypatch.setattr(World, "pulse", pulse)
    cli.main(["--home", str(tmp_path), "run"])
    assert seen == [False]


def test_a_new_address_leaves_the_peer_its_own_token(tmp_path):
    with closing(World(Config(home=tmp_path, default_model="openai:main"))) as home:
        home.ensure_initialized()
        home.federation.add_peer(name="tess", url="http://127.0.0.1:41001", token_env="TESS_TOKEN")
        assert cli.main(["--home", str(tmp_path), "peer", "add", "--name", "tess", "--url", "http://127.0.0.1:41002"]) == 0
        peer = home.federation.get_peer("tess")
        assert (peer["url"], peer["token_env"]) == ("http://127.0.0.1:41002", "TESS_TOKEN")
        assert home.federation.add_peer(name="nora", url="http://127.0.0.1:41003")["token_env"] == "FEDERATION_TOKEN"
        server = create_server(home, host="127.0.0.1", port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/peers", b'{"name": "tess", "url": "http://127.0.0.1:41004"}',
                                         {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=5):
            server.shutdown()
        server.server_close()
        assert home.federation.get_peer("tess")["token_env"] == "TESS_TOKEN"


@pytest.mark.skipif(sys.platform == "win32", reason="no such rights there")
def test_only_the_owner_reads_the_database_and_its_backups(tmp_path):
    def rights(folder):
        return {path.name: stat.S_IMODE(path.stat().st_mode) for path in folder.iterdir()}

    before = os.umask(0o022)
    try:
        path = tmp_path / "home" / "anima.db"
        with closing(Store(path)) as store:
            store.kv_set("letter", "private")
            assert set(rights(path.parent)) == {"anima.db", "anima.db-wal", "anima.db-shm"}
            assert set(rights(path.parent).values()) == {0o600}
            old = tmp_path / "backups" / "anima-20260101-000000.db"
            old.parent.mkdir()
            old.write_bytes(path.read_bytes())
            store.backup(old.parent)
            assert len(rights(old.parent)) == 2 and set(rights(old.parent).values()) == {0o600}
        os.chmod(path, 0o644)  # of an earlier build
        with closing(Store(path)) as store:
            assert store.kv_get("letter") == "private" and set(rights(path.parent).values()) == {0o600}
    finally:
        os.umask(before)
