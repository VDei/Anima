"""What an owner does outside of the page: a config.json written by hand, the background service, the rights of the files."""

import json
import os
import plistlib
import re
import shlex
import socket
import sqlite3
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
from anima.core.world import World, _HomeLock
from anima.providers.base import Reply, ToolCall
from anima.store import SCHEMA, Store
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


@pytest.mark.parametrize("listed, running", [('{\n\t"LastExitStatus" = 0;\n\t"PID" = 812;\n};', True), ('{\n\t"LastExitStatus" = 256;\n};', False), ("", False)])
def test_a_service_that_ends_again_and_again_is_not_said_to_run(tmp_path, monkeypatch, capsys, listed, running):
    monkeypatch.setattr(deploy.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(deploy.subprocess, "run", lambda *args, **more: subprocess.CompletedProcess(args, 0 if listed else 113, listed, ""))
    assert cli.main(["--home", str(tmp_path), "service", "status"]) == 0
    assert f"Running: {running}" in capsys.readouterr().out


@pytest.fixture
def services(tmp_path, monkeypatch):
    """The service manager of a system. `broken` holds the commands that fail there."""
    def on(system, *broken):
        def run(command, **kwargs):
            stopped = system == "Darwin" and "list" in command and "unload" not in broken and not (tmp_path / "Library/LaunchAgents/loaded").exists()
            fails = stopped or not {"launchctl", "systemctl"}.isdisjoint(command) and any(word in command for word in broken)
            if system == "Darwin" and "unload" not in broken and command[1] in ("load", "unload"):
                (tmp_path / "Library/LaunchAgents/loaded").touch() if command[1] == "load" else (tmp_path / "Library/LaunchAgents/loaded").unlink(missing_ok=True)
            return subprocess.CompletedProcess(command, int(fails), "" if fails else "active", "Failed to connect to bus" if fails else "")

        monkeypatch.setattr(deploy.subprocess, "run", run)
        monkeypatch.setattr(deploy.platform, "system", lambda: system)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        return tmp_path / ("Library/LaunchAgents/com.anima.home.plist" if system == "Darwin" else ".config/systemd/user/anima.service")

    return on


@pytest.mark.parametrize("system, broken", [("Linux", "disable"), ("Darwin", "unload")])
def test_a_service_that_could_not_be_stopped_is_not_said_to_be_removed(tmp_path, services, capsys, system, broken):
    file, uninstall = services(system), ["--home", str(tmp_path / "a"), "service", "uninstall"]
    assert cli.main(["--home", str(tmp_path / "a"), "service", "install"]) == 0
    services(system, broken)
    assert cli.main(uninstall) == 1 and "may still run" in capsys.readouterr().err and file.exists()
    services(system)
    assert cli.main(uninstall) == 0 and "Removed" in capsys.readouterr().out and not file.exists()


def test_a_system_that_does_not_answer_is_not_taken_for_a_stopped_service(tmp_path, services, capsys):
    """After `sudo -iu anima` nobody reaches the services of this user."""
    services("Linux", "is-active")
    assert cli.main(["service", "status"]) == 1
    out, err = capsys.readouterr()
    assert "Failed to connect to bus" in err and "Running" not in out


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
@pytest.mark.parametrize("name", ["first home", 'Mica "Me" 100%h $HOME'])
def test_a_second_home_does_not_take_the_service_of_the_first(tmp_path, services, capsys, system, name):
    file = services(system)
    first, second = (["--home", str(tmp_path / one), "service"] for one in (name, "second"))
    assert cli.main([*first, "install"]) == 0 and cli.main([*first, "install", "--mode", "run"]) == 0  # the same home can change it
    before = file.read_text()
    assert cli.main([*second, "install"]) == 1
    assert str(tmp_path / name) in capsys.readouterr().err and file.read_text() == before
    assert cli.main([*second, "status"]) == 0 and f"Home: {tmp_path / name}" in capsys.readouterr().out


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_nor_that_of_a_service_that_names_no_home(tmp_path, services, capsys, system):
    """The guide shows one for a Mac. It is for the usual folder."""
    file = services(system)
    file.parent.mkdir(parents=True)
    guide = (Path(deploy.__file__).parent.parent / "docs/DEPLOY_VPS.md").read_text(encoding="utf-8")
    file.write_text(re.search(r"```xml\n(.*?)```", guide, re.S)[1] if system == "Darwin" else "[Service]\nExecStart=/x/anima run\n")
    before, usual = file.read_text(), tmp_path / ("Library/Application Support/Anima/home" if system == "Darwin" else ".local/share/anima/home")
    assert cli.main(["--home", str(tmp_path / "second"), "service", "install"]) == 1
    assert str(usual) in capsys.readouterr().err and file.read_text() == before
    assert cli.main(["--home", str(usual), "service", "install"]) == 0 and file.read_text() != before


@pytest.mark.parametrize("words, code", [([], 0), (["--name", "Mica", "--model", "splash:auto"], 0), (["--model", "openai:other"], 1), (["--name", "Nora"], 1)])
def test_init_says_that_a_home_was_there_already(tmp_path, capsys, words, code):
    assert cli.main(["--home", str(tmp_path), "init", "--name", "Mica", "--model", "splash:auto"]) == 0
    assert "changed nothing" not in capsys.readouterr().err
    assert cli.main(["--home", str(tmp_path), "init", *words]) == code
    out, err = capsys.readouterr()
    assert "Mica (primary) on model `splash:auto`" in out and ("changed nothing" in err) == bool(code)


def test_init_refuses_a_provider_that_does_not_exist(tmp_path, capsys):
    assert cli.main(["--home", str(tmp_path), "init", "--model", "claude:claude-opus-5-6"]) == 2
    assert "There is no provider 'claude'" in capsys.readouterr().err
    assert cli.main(["--home", str(tmp_path), "init", "--model", "anthropic:claude-opus-5-6"]) == 0


def test_what_the_residents_write_is_closed_to_other_users(tmp_path, monkeypatch):
    """So are the locks. Whoever could open one kept the home from starting."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for home in (tmp_path / "anima", tmp_path):  # his own folder stays as it is
        (home / "rooms").mkdir(parents=True, mode=0o755)  # an earlier build has made it
        home.chmod(0o755)
        with closing(World(Config(home=home, **SILENT))):
            assert (home / "rooms").stat().st_mode & 0o777 == 0o700
            assert home.stat().st_mode & 0o777 == (0o755 if home == tmp_path else 0o700)


def test_so_it_is_for_a_user_without_a_folder_of_his_own(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", Mock(side_effect=RuntimeError("Could not determine home directory.")))
    (tmp_path / "rooms").mkdir(mode=0o755)
    with closing(World(Config(home=tmp_path, **SILENT))):
        assert {path.stat().st_mode & 0o777 for path in (tmp_path, tmp_path / "rooms")} == {0o700}


def test_what_is_saved_is_on_the_disk(tmp_path):
    """After a power cut a letter was gone that Telegram had handed over some seconds before."""
    with closing(sqlite3.connect(tmp_path / "x.db")) as db:
        db.executescript(SCHEMA)
        assert (db.execute("PRAGMA synchronous").fetchone()[0], db.execute("PRAGMA fullfsync").fetchone()[0]) == (2, 1)


@pytest.mark.parametrize("system, written", [
    ("Linux", "Environment=ANIMA_HOME=%h/my home\nExecStart=/x/anima run"), ("Linux", 'ExecStart=/x/anima --home "%h/my home" run'),
    ("Linux", "ExecStart=/x/anima \\\n  --home='$HOME/my home' run"), ("Linux", 'ExecStart="/x/anima" "--home" "%h/my home" "run"'),
    ("Linux", 'Environment="ANIMA_HOME=%h/before"\nExecStart="/x/anima" "--home" "%h/my home" "run"'),  # he has moved the home, and changed one line
    ("Darwin", ["/x/anima", "--home", "{home}", "ui"]), ("Darwin", ["/x/anima", "--home={home}", "ui"]),
])
def test_a_service_written_by_hand_names_its_home_too(tmp_path, services, capsys, monkeypatch, system, written):
    monkeypatch.setenv("HOME", str(tmp_path))
    file, home = services(system), str(tmp_path / "my home")
    file.parent.mkdir(parents=True)
    file.write_bytes(f"[Service]\n{written}\n".encode() if system == "Linux"
                     else plistlib.dumps({"ProgramArguments": [word.format(home=home) for word in written]}))
    assert cli.main(["service", "status"]) == 0 and capsys.readouterr().out.endswith(f"Home: {home}\n")
    assert cli.main(["--home", str(tmp_path / "second"), "service", "install"]) == 1 and home in capsys.readouterr().err
    assert cli.main(["--home", home, "service", "install"]) == 0


def test_a_command_of_another_user_does_not_lock_the_service_out(tmp_path, monkeypatch):
    """`anima wait-sleep` typed as root during an update left files behind that the user of the service could not open, and nobody woke up any more."""
    given = []
    with closing(World(Config(home=tmp_path, **SILENT))) as home:
        home.ensure_initialized()
        assert cli.main(["--home", str(tmp_path), "wait-sleep", "--timeout", "0"]) == 0
        locks = list(tmp_path.glob(".wake-*.lock"))
        for lock in locks:
            lock.chmod(0o444)  # it belongs to root, who alone may write into it
        home.router.complete_with_failover = lambda *a, **k: (Reply(tool_calls=[ToolCall(id="s", name="sleep", arguments={"summary": "Fine"})]), "openai:main")
        assert locks and home.wake_being("primary", "manual")["ok"]
        with monkeypatch.context() as as_root:
            as_root.setattr(os, "geteuid", lambda: 0)
            as_root.setattr(os, "fchown", lambda number, *owner: given.append(owner))
            assert _HomeLock(tmp_path / ".new.lock").acquire()
            as_root.setattr(os, "fchown", Mock(side_effect=PermissionError))  # in some containers
            assert _HomeLock(tmp_path / ".newer.lock").acquire()
    assert given == [(tmp_path.stat().st_uid, tmp_path.stat().st_gid)]


def test_waiting_for_a_home_that_does_not_exist_does_not_create_it(tmp_path, capsys):
    """An update over SSH, in a shell without ANIMA_HOME."""
    assert cli.main(["--home", str(tmp_path / "wrong"), "wait-sleep", "--timeout", "0"]) == 1
    assert "There is no home in" in capsys.readouterr().err and not (tmp_path / "wrong" / "anima.db").exists()


@pytest.mark.parametrize("command", [["pause"], ["resume"], ["computer", "revoke"], ["computer", "deny"]])
def test_what_stops_her_is_not_confirmed_for_a_home_that_is_not_there(tmp_path, command):
    """In a shell without ANIMA_HOME it said "Home paused." and made a new home, while she went on."""
    with pytest.raises(SystemExit, match="There is no home in"):
        cli.main(["--home", str(tmp_path / "wrong"), *command])
    assert not (tmp_path / "wrong" / "anima.db").exists()
    cli.main(["--home", str(tmp_path), "init", "--name", "Mica"])
    assert cli.main(["--home", str(tmp_path), *command]) == 0


def test_a_sign_in_that_was_never_there_is_not_disconnected(tmp_path, capsys):
    cli.main(["--home", str(tmp_path), "init", "--name", "Mica"])
    capsys.readouterr()
    assert cli.main(["--home", str(tmp_path), "chatgpt", "disconnect"]) == 0
    assert "nothing has been disconnected" in capsys.readouterr().out


def test_the_log_of_a_service_has_each_line_at_once(tmp_path):
    """Python holds the lines back if nobody looks on, and they were lost with the stop."""
    script = ("import os, signal, sys\nfrom anima import cli\nfrom anima.core.world import World\n"
              "World.pulse = lambda self, **more: os.kill(os.getpid(), signal.SIGKILL)\ncli.main(sys.argv[1:])")
    said = subprocess.run([sys.executable, "-c", script, "--home", str(tmp_path), "run"], capture_output=True, text=True, timeout=60).stdout
    assert "Anima home running headless" in said


@pytest.mark.parametrize("command", [["run"], ["ui", "--no-browser", "--port", "0"]])
def test_a_home_that_runs_already_is_named_in_one_line(tmp_path, capsys, command):
    with closing(World(Config(home=tmp_path, **SILENT))) as running:
        running.config.save()
        running.start_daemon()
        try:
            code = cli.main(["--home", str(tmp_path), *command])
        except SystemExit as exc:
            code = exc.code
    said = capsys.readouterr().err if command == ["run"] else code
    assert "already owns this home" in said and code and (command == ["run"] or "`anima ui --no-browser` in its place" in said)


def test_a_port_that_is_taken_is_named_before_anybody_wakes(tmp_path, monkeypatch):
    monkeypatch.setattr(World, "start_background", Mock(side_effect=AssertionError))
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen(1)
        port = other.getsockname()[1]
        with pytest.raises(SystemExit, match=f"port {port}: .*in use"):
            cli.main(["--home", str(tmp_path), "ui", "--no-browser", "--port", str(port)])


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
