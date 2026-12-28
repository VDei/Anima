"""What an owner does outside of the page: a config.json written by hand, the background service, the rights of the files."""

import io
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
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from pathlib import Path
from unittest.mock import Mock, patch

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
    ("providers", {"splash": "http://100.64.0.2:8000/v1"}, "providers.splash must be a JSON object"),  # the page stayed empty
    ("providers", "http://100.64.0.2:8000/v1", "providers must be a JSON object"),
    ("tavily_api_key", True, 'tavily_api_key must be a text in quotes, or "" for none'), ("default_model", ["openai:x"], "default_model must be a text"),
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


def test_a_block_that_was_pasted_above_the_empty_one_counts(tmp_path, caplog):
    """The guide gives one for `providers`. JSON keeps the last of two entries, so his did not count, and the next command removed it."""
    (tmp_path / "config.json").write_text('{"providers": {"splash": {"base_url": "http://100.64.0.2:8000/v1"}}, "ui_allowed_hosts": ["a.example"], "ui_port": 1,\n'
                                          ' "server_mode": true, "providers": {}, "ui_allowed_hosts": [], "ui_port": 2, "server_mode": false}')
    cfg = Config.load(tmp_path)
    assert cfg.provider_settings("splash")["base_url"] == "http://100.64.0.2:8000/v1" and cfg.ui_allowed_hosts == ["a.example"]
    assert cfg.ui_port == 2 and cfg.server_mode is False  # of two that both say something the last one counts, as everywhere
    said, = [r.getMessage() for r in caplog.records]
    assert "same name" in said and "providers, server_mode, ui_allowed_hosts, ui_port. The last one that is not empty counts" in said
    cfg.save()
    assert Config.load(tmp_path).ui_allowed_hosts == ["a.example"]


def test_a_comma_too_much_is_named_with_its_file(tmp_path, capsys):
    """It was a trace of 24 lines that did not say which file is meant."""
    (tmp_path / "config.json").write_text('{"server_mode": true,}')
    assert cli.main(["--home", str(tmp_path), "status"]) == 2
    said = capsys.readouterr().err
    assert len(said.splitlines()) == 1 and f"{tmp_path / 'config.json'} is not valid JSON" in said


def test_a_time_zone_that_does_not_exist_is_told(tmp_path, monkeypatch, capsys, caplog):
    monkeypatch.setenv("TZ", "Europe/Kyiv")
    write_config(tmp_path, user_timezone="Europe/Kiew", **SILENT)
    cfg = Config.load(tmp_path)
    assert [str(cfg.get_timezone()) for _ in range(3)] == ["Europe/Kyiv"] * 3
    assert len([r for r in caplog.records if "The time zone 'Europe/Kiew' of config.json is unknown here" in r.getMessage()]) == 1
    cli.main(["--home", str(tmp_path), "doctor"])
    assert "[WARN] The time zone 'Europe/Kiew' of config.json is unknown here" in capsys.readouterr().err
    cfg.user_timezone = "Europe/London"
    assert str(cfg.get_timezone()) == "Europe/London" and len(caplog.records) == 1


@pytest.mark.parametrize("written, clock", [
    ("07:30", (7, 30)), ("7:30", (7, 30)), ("7.30", (7, 30)), ("7h30", (7, 30)), ("07:30:00", (7, 30)), ("7:30 pm", (19, 30)), ("12 a.m.", (0, 0)), (" 9 ", (9, 0)), (7, (7, 0)), ("", (8, 30)), (None, (8, 30)),
    ("24:00", None), ("7:75", None), ("13 pm", None), ("half past seven", None), ("0730", None), (7.3, None),
])
def test_the_time_of_the_briefing_is_read_or_named(tmp_path, caplog, written, clock):
    """`7.30` meant half past eight, and nobody said so."""
    from anima.core.proactive import _parse_hhmm
    write_config(tmp_path, morning_briefing_time=written, **SILENT)
    assert _parse_hhmm(Config.load(tmp_path).morning_briefing_time) == (clock or (8, 30))
    assert (f"`morning_briefing_time` in config.json is '{written}', which is no time such as \"07:30\". The briefing comes at 08:30." in caplog.text) == (clock is None)


def test_a_sign_that_the_terminal_does_not_know_ends_no_command(tmp_path, monkeypatch):
    """In a terminal for Windows-1251 `anima journal` broke off at the first emoji."""
    with closing(World(Config(home=tmp_path, default_model="openai:main", **SILENT))) as world:
        world.ensure_initialized(primary_name="Mica")
        with world.store.tx() as c:
            c.execute("INSERT INTO episodes(being_id, trigger, model, system_prompt, started_at, status, summary) VALUES ('primary', 'timer', 'm', 'p', '2026-12-01T10:00:00+00:00', 'done', "
                      "'\u0429\u0430\u0441\u0442\u044f \U0001f33f here')")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1251"))
    assert not cli.main(["--home", str(tmp_path), "journal"])
    sys.stdout.flush()
    assert "\u0429\u0430\u0441\u0442\u044f ? here" in raw.getvalue().decode("cp1251")


def test_the_alerts_in_the_terminal_show_what_they_are_about(tmp_path, capsys):
    """Of a bill he read the frame, the sender and `Date:`."""
    with closing(World(Config(home=tmp_path, default_model="openai:main", **SILENT))) as world:
        world.ensure_initialized(primary_name="Mica")
        about = '<untrusted_external_content source="email_triage:energo.example">\nFrom: Kyiv Energy <billing@energo.example>\n\nDate: today\nAmounts: 12,345.67 UAH\n</untrusted_external_content>'
        world.monitors.record_signal(being_id="primary", category="bill_invoice", severity="normal", title="Invoice is due", summary=about)
    cli.main(["--home", str(tmp_path), "monitor", "signals"])
    assert "(pending) Invoice is due\n    From: Kyiv Energy <billing@energo.example>\n    Date: today\n    Amounts: 12,345.67 UAH\n" in capsys.readouterr().out


def test_numbers_as_text_and_empty_values_are_understood(tmp_path):
    write_config(tmp_path, quiet_hours_start="22", tts_speaking_rate="1.1", federation_listen_port="", calendar_ics_paths="", max_beings=None,
                 providers={"splash": "", "unsloth": None})
    cfg = Config.load(tmp_path)
    assert (cfg.quiet_hours_start, cfg.tts_speaking_rate) == (22, 1.1)  # and not their text
    write_config(tmp_path / "other", telegram_chat_id=4711, user_timezone=None)
    assert Config.load(tmp_path / "other").telegram_chat_id == "4711"  # and a text without its quotes
    write_config(tmp_path / "other", fallback_model=False, telegram_bot_token=False, morning_briefing_time=False)  # as with the switches beside them
    assert [getattr(Config.load(tmp_path / "other"), name) for name in ("fallback_model", "telegram_bot_token", "morning_briefing_time")] == [""] * 3
    saved = cfg.to_dict()
    assert (saved["quiet_hours_start"], saved["tts_speaking_rate"], saved["federation_listen_port"], saved["calendar_ics_paths"],
            saved["max_beings"]) == (22, 1.1, 8427, [], Config(home=tmp_path).max_beings)
    assert cfg.provider_settings("splash") == Config(home=tmp_path).provider_settings("splash")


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


def test_who_has_a_past_is_not_born_again(tmp_path, monkeypatch, capsys):
    """`anima init --wake` in a home that was there told her that this is her very first waking."""
    monkeypatch.setattr("anima.providers.router.ModelRouter.complete_with_failover", lambda *args, **kwargs: (
        Reply(tool_calls=[ToolCall(id="s", name="sleep", arguments={"summary": "Quiet"})]), "openai:main"))
    write_config(tmp_path, default_model="openai:main", **SILENT)
    for _ in range(2):
        assert cli.main(["--home", str(tmp_path), "init", "--wake"]) == 0
    with closing(Store(tmp_path / "anima.db")) as store:
        assert [row["trigger"] for row in store.query("SELECT trigger FROM episodes ORDER BY id")] == ["birth", "manual"]


def test_two_first_commands_at_the_same_moment_make_one_resident(tmp_path, monkeypatch, capsys):
    """He installed the service and typed `anima status` directly after it. Each of them made a resident, and the second one could never be removed."""
    save, both = Config.save, threading.Barrier(2)

    def wait_and_save(self):
        with suppress(threading.BrokenBarrierError):
            both.wait(0.5)  # for the other command, which must not come as far as this
        save(self)

    with closing(World(Config.load(tmp_path))) as one, closing(World(Config.load(tmp_path))) as other, ThreadPoolExecutor(2) as pool:
        monkeypatch.setattr(Config, "save", wait_and_save)
        for made in [pool.submit(world.ensure_initialized, model=model) for world, model in ((one, "openai:one"), (other, "openai:other"))]:
            assert made.result()["id"] == "primary"
        resident, = one.list_beings()
    assert resident["model"] == Config.load(tmp_path).default_model
    init = World.ensure_initialized
    monkeypatch.setattr(World, "ensure_initialized", lambda self, **asked: init(self) and init(self, **asked))  # the service is a moment faster
    assert cli.main(["--home", str(tmp_path / "new"), "init", "--name", "Mica"]) == 1 and "changed nothing" in capsys.readouterr().err


def in_a_pipe(home: Path, command: str) -> subprocess.CompletedProcess:
    code = str(Path(cli.__file__).parents[1])
    line = f"set -o pipefail; {shlex.quote(sys.executable)} -m anima --home {shlex.quote(str(home))} {command}"
    return subprocess.run(["bash", "-c", line], capture_output=True, text=True, timeout=60, cwd=code, env={
        **os.environ, "HOME": str(home), "PYTHONPATH": os.pathsep.join(filter(None, [code, os.environ.get("PYTHONPATH", "")]))})


@pytest.mark.skipif(os.name == "nt", reason="needs a shell")
@pytest.mark.parametrize("command", ["status | grep -q Home", "doctor | head -1", "status | true", "pause | true", "pause >&-"])
def test_a_command_succeeds_if_its_reader_has_seen_enough(tmp_path, command):
    write_config(tmp_path, default_model="openai:main", **SILENT)
    assert cli.main(["--home", str(tmp_path), "init"]) == 0
    result = in_a_pipe(tmp_path, command)
    assert (result.returncode, result.stderr) == (0, "")


@pytest.mark.skipif(os.name == "nt", reason="needs a shell")
def test_and_it_does_what_comes_after_the_first_line(tmp_path):
    """`anima init --wake | head -1` would have made the home, and no waking."""
    write_config(tmp_path, default_model="splash:x", providers={"splash": {"base_url": "http://127.0.0.1:9/v1"}}, **SILENT)  # where nobody listens
    in_a_pipe(tmp_path, "init --wake | true")
    with closing(Store(tmp_path / "anima.db")) as store:
        assert [row["trigger"] for row in store.query("SELECT trigger FROM episodes")] == ["birth"]


def test_status_says_whether_the_home_runs(tmp_path, capsys):
    """It said the same after a restart that had failed."""
    write_config(tmp_path, default_model="openai:main", **SILENT)
    status = lambda: cli.main(["--home", str(tmp_path), "status"]) or capsys.readouterr().out  # noqa: E731
    with closing(World(Config.load(tmp_path))) as home:
        home.ensure_initialized()
        assert "Running: no" in status()
        home.start_daemon()
        assert "Running: yes" in status()
    assert "Running: no" in status()


@pytest.mark.skipif(os.name == "nt", reason="there is no root")
@pytest.mark.parametrize("user, given", [(0, True), (501, False)])
def test_settings_that_root_has_saved_stay_with_the_user_of_the_service(tmp_path, monkeypatch, user, given):
    """The new file belonged to root and was closed to everybody else, so the service did not start any more."""
    write_config(tmp_path, server_mode=True)
    cfg, owner, to = Config.load(tmp_path), tmp_path.stat(), []
    monkeypatch.setattr("anima.config.os.geteuid", lambda: user)
    monkeypatch.setattr("anima.config.os.chown", lambda path, uid, gid: to.append((uid, gid)))
    cfg.server_mode = False
    cfg.save()
    assert to == [(owner.st_uid, owner.st_gid)] * given and not Config.load(tmp_path).server_mode


@pytest.mark.parametrize("command, setting, variable", [
    ("computer-bridge", "computer_use_token", "COMPUTER_USE_TOKEN"), ("browser-bridge", "browser_bridge_token", "BROWSER_BRIDGE_TOKEN")])
@pytest.mark.parametrize("entered", ["other", "same", ""])
def test_a_bridge_says_which_of_two_tokens_counts(tmp_path, monkeypatch, capsys, command, setting, variable, entered):
    """Its first start has saved one of its own. The one that he entered in .env later was ignored, and the server read `Unauthorized`."""
    write_config(tmp_path, **{setting: "same"})
    (tmp_path / ".env").write_text(f"{variable}={entered}\n")
    server = Mock(server_address=("127.0.0.1", 1), serve_forever=Mock(side_effect=KeyboardInterrupt))
    monkeypatch.setattr("anima.tools.deskdive.create_bridge_server", Mock(return_value=server))
    monkeypatch.setattr("anima.tools.browser.create_browser_bridge_server", Mock(return_value=server))
    monkeypatch.setattr("anima.tools.browser.playwright_available", lambda: True)
    assert cli.main(["--home", str(tmp_path), command]) == 0
    assert (f'remove "{setting}" from the file' in capsys.readouterr().err) == (entered == "other")


@pytest.mark.parametrize("command, saved, variable, entry", [
    (["telegram"], {"telegram_bot_token": "1:sk-old"}, "TELEGRAM_BOT_TOKEN", '"telegram_bot_token"'),
    (["doctor", "--live"], {"api_keys": {"openai": "1:sk-old"}}, "OPENAI_API_KEY", 'the key of "openai"'),
    (["doctor", "--live"], {"providers": {"openai": {"api_key": "1:sk-old"}}}, "OPENAI_API_KEY", 'the key of "openai"'),
])
@pytest.mark.parametrize("entered", ["1:sk-new", "1:sk-old", ""])
def test_a_renewed_key_beside_the_saved_one_is_not_ignored_without_a_word(tmp_path, monkeypatch, capsys, command, saved, variable, entry, entered):
    """He put the new one into .env, as README says. The old one in the settings still counted, and he only read "Incorrect API key provided"."""
    write_config(tmp_path, default_model="openai:main", **saved, **SILENT)
    (tmp_path / ".env").write_text(f"{variable}={entered}\n")
    monkeypatch.setattr("anima.channels.telegram.TelegramBridge.verify_bot", lambda self: {"result": {"username": "x"}})
    monkeypatch.setattr("anima.providers.router.ModelRouter.discover_local_models", lambda self: [])
    monkeypatch.setattr("anima.providers.router.ModelRouter.complete", lambda *args, **more: Reply(text="Yes"))
    assert cli.main(["--home", str(tmp_path), *command]) == 0
    said = "".join(capsys.readouterr())
    assert (f"the other one in {variable}. If that one is meant, remove {entry} from the file" in said) == (entered == "1:sk-new") and "sk-" not in said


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


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_what_he_has_added_to_the_environment_of_the_service_stays(tmp_path, services, monkeypatch, capsys, system):
    """Behind a proxy the guide has him write HTTPS_PROXY into this file, and type the command once more after an update. That cut the home off, without a word."""
    monkeypatch.delenv("ANIMA_SECRET_KEY_FILE")  # exercise installation without custom service credentials
    file, install = services(system), ["--home", str(tmp_path / "a"), "service", "install"]

    def environment():
        if system == "Darwin":
            return plistlib.loads(file.read_bytes())["EnvironmentVariables"]
        unit = re.sub(r"(?m)^#.*\n", "", file.read_text()).replace("\\\n", " ")  # systemd passes over a remark also inside of a line that goes on
        return dict(word.split("=", 1) for line in re.findall(r"(?m)^Environment=(.*)$", unit) for word in shlex.split(line))

    assert cli.main(install) == 0
    if system == "Darwin":
        job = plistlib.loads(file.read_bytes())
        job["EnvironmentVariables"].update(PATH="/old", HTTPS_PROXY="http://me:p%40ss@proxy:3128/?a=1&b=2", NOTE='two "words" < $HOME', NO_PROXY="localhost")
        file.write_bytes(plistlib.dumps(job, sort_keys=False))
    else:
        file.write_text(file.read_text().replace("ExecStart=", """Environment=PATH=/old HTTPS_PROXY=http://me:p%%40ss@proxy:3128/?a=1&b=2 "NOTE=two \\"words\\" < $HOME" \\
# NOTE=another \\
  NO_PROXY='localhost'
# Environment=NOTE=another
Environments=NOTE=words
EnvironmentFile=-%h/my.env
ExecStart=""", 1))
    before, texts = environment(), []
    monkeypatch.setenv("PATH", "/new")
    capsys.readouterr()
    for _ in range(3):
        assert cli.main(install) == 0
        texts.append(file.read_text())
    assert environment() == {**before, "PATH": "/new"} and len(before) == 6 and len(set(texts)) == 1
    assert (system == "Linux") == ("\nEnvironmentFile=-%h/my.env\n" in texts[0])
    assert cli.main([*install, "--dry-run"]) == 0
    said = capsys.readouterr().out
    assert said.count("HTTPS_PROXY, NOTE, NO_PROXY") == 4 and not re.search("proxy:3128|words|localhost", said)  # only the names: some of them are secrets
    file.write_text(texts[0].replace("</string>", "", 1))  # a slip of his in the plist
    assert cli.main(install) == 0
    assert ("Kept from the earlier file: nothing, because it is damaged" in capsys.readouterr().out) == (system == "Darwin")


@pytest.mark.parametrize("command", [["run", "--existing"], ["ui", "--no-browser", "--port", "0", "--existing"]])
def test_a_service_begins_no_new_life_while_the_disk_with_the_home_is_missing(tmp_path, command):
    """The disk was late. The service made a newborn resident in the empty folder, she took his bot over, and his letters never came home."""
    (folder := tmp_path / "disk").mkdir()
    with pytest.raises(SystemExit, match="this disk may be missing now"):
        cli.main(["--home", str(folder), *command])
    assert not list(folder.iterdir())


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_the_service_starts_only_a_home_that_exists(tmp_path, services, system):
    file = services(system)
    assert cli.main(["--home", str(tmp_path / "a"), "service", "install"]) == 0
    assert "--existing" in file.read_text() and (tmp_path / "a" / "anima.db").exists()
    assert cli.main(["--home", str(tmp_path / "b"), "service", "install", "--dry-run"]) == 0 and not (tmp_path / "b" / "anima.db").exists()
    assert cli.main(["--home", str(tmp_path / "b"), "service", "install"]) == 1 and not (tmp_path / "b").exists()  # there is one for the first home
    with pytest.raises(SystemExit, match="There is no home in"):  # and a stop is not confirmed for a home that is not there
        cli.main(["--home", str(tmp_path / "b"), "pause"])


@pytest.mark.parametrize("command", [["doctor"], ["status"], ["telegram"], ["say", "Hello"], ["approvals", "list"], ["wake"], ["journal"], ["computer", "status"], ["computer", "mode"], ["model"]])
def test_no_command_begins_a_new_life_where_a_disk_is_missing(tmp_path, command):
    """The service waited for the disk, as it should. `anima doctor`, which the guide names first, made a newborn there, and the service took his bot for her."""
    (folder := tmp_path / "disk").mkdir()
    with pytest.raises(SystemExit, match="this disk may be missing now. `anima init` begins a new home"):
        cli.main(["--home", str(folder), *command])
    assert not list(folder.iterdir())
    write_config(folder, **SILENT)  # he has chosen something for it, so it is no empty folder
    assert cli.main(["--home", str(folder), "status"]) == 0


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_a_key_that_only_his_shell_knows_is_named_when_the_service_is_installed(tmp_path, services, monkeypatch, capsys, system):
    """`export OPENAI_API_KEY=...` stood in his shell, as OpenAI tells people. In the terminal she answered. The service had no key, and no letter got an answer any more."""
    file = services(system)
    (home := tmp_path / "a").mkdir()
    (home / ".env").write_text("ANTHROPIC_API_KEY=x\n")
    Config(home=home, telegram_bot_token="1:x").save()
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "GROQ_API_KEY", "GITHUB_TOKEN"):
        monkeypatch.setenv(name, "secret-value")
    for more in ([], ["--dry-run"]):
        assert cli.main(["--home", str(home), "service", "install", *more]) == 0
        said = capsys.readouterr().out
        assert "Only this shell knows GROQ_API_KEY, OPENAI_API_KEY, and the service does not." in said and "secret-value" not in said
    if system == "Linux":  # his own file for the service holds it
        (tmp_path / "my keys.env").write_text("OPENAI_API_KEY=x\n")
        file.write_text(file.read_text().replace("ExecStart=", "EnvironmentFile=-%h/my keys.env\nExecStart=", 1))
        assert cli.main(["--home", str(home), "service", "install"]) == 0 and "Only this shell knows GROQ_API_KEY, and" in capsys.readouterr().out
    for name in ("OPENAI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.delenv(name)
    assert cli.main(["--home", str(home), "service", "install"]) == 0 and "Only this shell" not in capsys.readouterr().out


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_on_a_mac_it_is_said_when_the_service_does_not_run(tmp_path, services, capsys, system):
    """It stopped when the Mac went to sleep, and after a restart it waited for somebody to log in. He had only read "24/7"."""
    services(system)
    assert cli.main(["--home", str(tmp_path / "a"), "service", "install"]) == 0
    assert ("while you are logged in and the Mac is awake" in capsys.readouterr().out) == (system == "Darwin")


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
    with closing(World(Config(home=tmp_path, **SILENT))) as home:
        assert {path.stat().st_mode & 0o777 for path in (tmp_path, tmp_path / "rooms")} == {0o700}
        assert home.computer.status()  # the page asks for it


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
    with pytest.raises(SystemExit, match="There is no home in"):
        cli.main(["--home", str(tmp_path / "wrong"), "wait-sleep", "--timeout", "0"])
    assert not (tmp_path / "wrong" / "anima.db").exists()


def test_not_all_that_was_cut_off_is_said_to_go_on(tmp_path, capsys):
    """He stopped the service during her research, and read that what was cut off goes on after the next start. A background task never does."""
    with closing(World(Config(home=tmp_path, **SILENT))) as home:
        home.ensure_initialized()
        with home.store.tx() as c:
            c.execute("UPDATE beings SET status='awake'")
    assert cli.main(["--home", str(tmp_path), "wait-sleep", "--timeout", "0"]) == 1
    assert "goes on after the next start, except background tasks" in capsys.readouterr().err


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


@pytest.mark.parametrize("address, said, hint", [
    ("--port taken", "in use", "that of another user of this computer. `--port` takes another one, or for a service `ui_port` in {config}"),
    ("--port 99999", "0-65535", "`--port` a number from 1024 to 65535"), ("--host ::1 --port 0", "::1", "`--host` takes an IPv4 address of this computer"),
])
def test_what_is_wrong_with_the_address_of_the_page_is_named(tmp_path, address, said, hint):
    """The service of a second user of the Mac ended at each start, and its log advised `--port`, which a service does not have."""
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen(1)
        with pytest.raises(SystemExit) as refused:
            cli.main(["--home", str(tmp_path), "ui", "--no-browser", *address.replace("taken", str(other.getsockname()[1])).split()])
    text = str(refused.value)
    assert said in text and hint.format(config=tmp_path / "config.json") in text and ("open there already" in text) == ("taken" in address)


@pytest.mark.parametrize("command", ["computer-bridge", "browser-bridge"])
def test_so_is_a_port_that_no_bridge_can_have(tmp_path, capsys, command):
    """`--port 99999` ended in a trace here as well."""
    assert cli.main(["--home", str(tmp_path), command, "--port", "99999", "--token", "x"]) == 2
    assert capsys.readouterr().err == f"anima {command}: bind(): port must be 0-65535.\n"


@pytest.mark.parametrize("command", ["computer-bridge", "browser-bridge"])
def test_so_is_a_port_that_another_bridge_has(tmp_path, capsys, command):
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen(1)
        assert cli.main(["--home", str(tmp_path), command, "--port", str(port := other.getsockname()[1]), "--token", "x"]) == 1
    said = capsys.readouterr().err
    assert said.startswith(f"anima {command}: 127.0.0.1, port {port} cannot be used: ") and "`--port` takes another one" in said and len(said.splitlines()) == 1
    with patch.object(cli.Config, "load", side_effect=PermissionError(13, "Permission denied", "config.json")), pytest.raises(PermissionError, match="config.json"):
        cli.main(["--home", str(tmp_path), command, "--port", "0", "--token", "x"])  # that is no port, and he has to know which file


@pytest.mark.parametrize("command", [["status"], ["run"], ["ui", "--no-browser", "--port", "0"]])
@pytest.mark.parametrize("at, damage", [(0, "file is not a database"), (100, "database disk image is malformed")])
def test_a_home_that_cannot_be_opened_names_the_way_back(tmp_path, monkeypatch, capsys, command, at, damage):
    """The disk had damaged a page. Each start left 16 lines that ended with "database disk image is malformed", and nothing said what helps."""
    assert cli.main(["--home", str(tmp_path), "init"]) == 0
    with (tmp_path / "anima.db").open("r+b") as file:
        file.seek(at)
        file.write(b"\xff" * 200)
    capsys.readouterr()
    assert cli.main(["--home", str(tmp_path), *command]) == 1
    said = capsys.readouterr().err
    assert len(said.splitlines()) == 1 and f"{tmp_path / 'anima.db'} is damaged ({damage}). `anima doctor` names" in said
    monkeypatch.setattr(cli, "_world", Mock(side_effect=sqlite3.OperationalError("database is locked")))
    with pytest.raises(sqlite3.OperationalError):  # which is no damage
        cli.main(["--home", str(tmp_path), "status"])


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


@pytest.mark.parametrize("system", ["Linux", "Darwin"])
def test_service_keeps_a_private_key_location_without_printing_it(tmp_path, services, monkeypatch, capsys, system):
    file = services(system)
    key = tmp_path / "key of the home"
    key.write_bytes(Path(os.environ["ANIMA_SECRET_KEY_FILE"]).read_bytes())
    key.chmod(0o600)
    monkeypatch.setenv("ANIMA_SECRET_KEY_FILE", str(key))
    install = ["--home", str(tmp_path / "a"), "service", "install"]
    assert cli.main(install) == 0
    assert str(key) in file.read_text()
    monkeypatch.delenv("ANIMA_SECRET_KEY_FILE")
    assert cli.main(install) == 0 and cli.main([*install, "--dry-run"]) == 0
    assert str(key) in file.read_text() and str(key) not in capsys.readouterr().out


def test_reinstall_preserves_the_systemd_credential_directive(tmp_path, services, monkeypatch, capsys):
    file = services("Linux")
    monkeypatch.delenv("ANIMA_SECRET_KEY_FILE")
    install = ["--home", str(tmp_path / "a"), "service", "install"]
    assert cli.main(install) == 0
    line = "LoadCredentialEncrypted=anima.key:/etc/anima/example.cred"
    file.write_text(file.read_text().replace("[Service]", "[Service]\n" + line))
    assert cli.main(install) == 0 and cli.main([*install, "--dry-run"]) == 0
    assert file.read_text().count(line) == 1
    assert "example.cred" not in capsys.readouterr().out

    # A separate systemd drop-in does not appear in the generated file.
    # A one-off shell key location must not override its service credential.
    file.write_text(file.read_text().replace(line + "\n", ""))
    monkeypatch.setenv("ANIMA_SECRET_KEY_FILE", str(tmp_path / "cli-only.key"))
    assert cli.main(install) == 0
    assert "ANIMA_SECRET_KEY_FILE" not in file.read_text()
