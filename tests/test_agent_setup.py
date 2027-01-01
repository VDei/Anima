"""Exercise the real subprocess boundary without installing a package or contacting a provider."""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from anima import cli
from anima.core import agent_profiles as profiles
from anima.web import agent_setup, connections
from anima.web.server import create_server
from test_cli_agents import home, settled, started, until  # noqa: F401

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX CLIs")


@pytest.fixture
def setup(home, monkeypatch, tmp_path):
    # This fixture uses disposable HOME directories with no real system keychain.
    monkeypatch.setattr(profiles, "_MAC", False)
    key = tmp_path / "key"
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o600)
    monkeypatch.setenv("ANIMA_SECRET_KEY_FILE", str(key))
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-setup")
    session = agent_setup.AgentSetup(home)
    yield session
    session.close()


def executable(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\nimport os, sys, time, json\nfrom pathlib import Path\n" + body)
    path.chmod(0o700)


def poll(setup, name, answer, field="result"):
    deadline = time.monotonic() + 10
    while field not in answer:
        assert "result" not in answer and time.monotonic() < deadline, answer
        time.sleep(0.03)
        answer = setup.handle({"name": name, "action": "poll", "ticket": answer["ticket"]})
    return answer


def perform(setup, name, action, **extra):
    return poll(setup, name, setup.handle({"name": name, "action": action, **extra}))["result"]


CODEX = """
assert "ANIMA_SECRET_KEY_FILE" not in os.environ and "OPENAI_API_KEY" not in os.environ
folder = Path(os.environ["CODEX_HOME"])
if "--version" in sys.argv:
    print("codex 1")
elif "--device-auth" in sys.argv:
    print("private diagnostic never returned", flush=True)
    print("https://auth.openai.com/codex/device\\n  ABCD-12345", flush=True)
    while not (folder / "confirm").exists(): time.sleep(0.02)
    (folder / "session").write_text("private")
elif "status" in sys.argv:
    sys.exit(0 if (folder / "session").exists() else 1)
else:
    assert "workspace-write" in sys.argv and (folder / "session").read_text() == "private"
    print("agent ran in the correct account")
"""


def test_private_install_login_delegation_disconnect(home, setup, tmp_path):
    executable(tmp_path / "bin/node", "")
    executable(tmp_path / "bin/npm", f"""
assert sys.argv[-1] == "@openai/codex"
assert list(json.loads(Path("package.json").read_text())["allowScripts"]) == ["@openai/codex"]
assert 'OPENAI_API_KEY' not in os.environ
target = Path(sys.argv[sys.argv.index("--prefix") + 1]) / "node_modules/.bin/codex"
target.parent.mkdir(parents=True)
target.write_text({("#!" + sys.executable + chr(10) + "import os,sys,time; from pathlib import Path" + chr(10) + CODEX)!r})
target.chmod(0o700)
""")
    assert perform(setup, "codex", "install", package="not-used") == "installed"
    executable(tmp_path / "bin/codex", "raise SystemExit(4)")
    assert profiles.program(home.config.home, "codex").startswith(str(home.config.home))
    answer = poll(setup, "codex", setup.handle({"name": "codex", "action": "login"}), "url")
    assert answer["device"] == "ABCD-12345" and "diagnostic" not in str(answer)
    assert "ABCD-12345" not in str(connections.overview(home.config))
    with pytest.raises(agent_setup.SetupError, match="expired"):
        setup.handle({"action": "poll", "name": "codex", "ticket": "wrong"})
    with pytest.raises(agent_setup.SetupError, match="busy"):
        setup.handle({"action": "login", "name": "codex"})
    profile = next(profiles.root(home.config.home, "codex").glob("profile-*"))
    (profile / ".codex/confirm").touch()
    assert poll(setup, "codex", answer)["result"] == "verified"
    assert perform(setup, "codex", "check") == "verified"
    task, folder = started(home)
    assert settled(home, task)["status"] == "done"
    assert "agent ran in the correct account" in (folder / "answer.txt").read_text()
    assert perform(setup, "codex", "disconnect") == "off"
    assert not profile.exists()
    assert not home.cli_agents.start(being_id="primary", agent="codex", goal="hi")["ok"]
    assert perform(setup, "codex", "host") == "host"
    assert profiles.managed_env(home.config.home, "codex") is None


@pytest.mark.parametrize("name,url", [("claude","https://claude.ai/oauth/authorize?state=a"),
                                      ("agy","https://accounts.google.com/o/oauth2/v2/auth?state=a")])
def test_manual_code_and_failed_replacement_preserve_first_session(home, setup, tmp_path, name, url):
    path = tmp_path / "bin" / name
    executable(path, f"""
if "--help" in sys.argv: print("login")
elif "status" in sys.argv or "--status" in sys.argv:
    sys.exit(0 if Path("ok").exists() else 1)
elif "login" in sys.argv:
    print("https://unrelated.example/oauth\\n{url}", flush=True)
    if input() != "valid#state": sys.exit(1)
    Path("ok").touch()
""")
    for code, result in (("valid#state", "verified"), ("wrong", "signin_failed")):
        answer = poll(setup, name, setup.handle({"action": "login", "name": name}), "url")
        assert answer["url"] == url
        req = {"ticket": answer["ticket"], "action": "code", "name": name}
        with pytest.raises(agent_setup.SetupError, match="invalid"):
            setup.handle({**req, "code": "two\nlines"})
        setup.handle({**req, "code": code})
        assert poll(setup, name, answer)["result"] == result
        assert perform(setup, name, "check") == "verified"
        assert len(list(profiles.root(home.config.home, name).glob("profile-*"))) == 1
    assert home.config.cli_agents == ["codex"]


@pytest.mark.parametrize("name,provider", [("qwen","dashscope"), ("opencode","openai"), ("opencode","anthropic"), ("opencode","opencode-go")])
def test_key_in_vault_and_only_sent_to_selected_cli(home, setup, monkeypatch, tmp_path, name, provider):
    secret = "sample-agent-only-value"
    checked = []
    monkeypatch.setattr(agent_setup, "_check_key", lambda p,k: checked.append((p,k)) or "verified")
    executable(tmp_path / "bin" / name, f"""
value = os.environ[{profiles.KEYS[name][provider]!r}]
assert "--model" in sys.argv and sys.argv[sys.argv.index("--model")+1] in ("model-1", "{provider}/model-1")
assert "ANIMA_SECRET_KEY_FILE" not in os.environ
assert "ANIMA_AGENT_KEY_NAME" not in os.environ
print("answer " + value[:7], end="", flush=True)
time.sleep(0.1)
print(value[7:])
print(value, file=sys.stderr)
""")
    assert perform(setup, name, "login", key=secret, provider=provider, model="model-1") == "verified"
    assert checked == [("opencode_go" if provider == "opencode-go" else provider,secret)]
    info = profiles.account(home.config.home, name)
    folder = profiles.root(home.config.home, name)
    assert "key" not in info and secret not in (folder / profiles.ACCOUNT).read_text()
    assert secret not in str(connections.overview(home.config))
    assert secret not in str(profiles.managed_env(home.config.home, "codex"))
    assert not home.config.cli_agents_full_access
    if name == "opencode":
        assert not home.cli_agents.start(being_id="primary", agent=name, goal="hi")["ok"]
    home.config.mutate(lambda c: setattr(c, "cli_agents", [name]))
    if name == "opencode":
        home.config.mutate(lambda c: setattr(c, "cli_agents_full_access", [name]))
    task, work = started(home, agent=name)
    row = settled(home, task)
    assert row["status"] == "done" and secret not in str(row)
    for f in ("answer.txt", "log.txt", "report.md"):
        assert secret not in (work / f).read_text()
    assert "[redacted]" in (work / "answer.txt").read_text()
    assert perform(setup, name, "disconnect") == "off"
    assert not list((folder/".credentials").glob("*.bin"))


def test_cancel_is_scoped_and_drops_challenge(setup, tmp_path):
    executable(tmp_path / "bin/codex", CODEX)
    answer = poll(setup, "codex", setup.handle({"action": "login", "name": "codex"}), "url")
    with pytest.raises(agent_setup.SetupError):
        setup.handle({"action": "cancel", "name": "agy", "ticket": answer["ticket"]})
    setup.handle({"action": "cancel", "name": "codex", "ticket": answer["ticket"]})
    assert poll(setup, "codex", answer)["result"] == "cancelled"
    assert not list(profiles.root(setup.home,"codex").glob("profile-*"))


def test_busy_account_cannot_be_removed(home, setup, tmp_path):
    executable(tmp_path / "bin/codex", "time.sleep(25)")
    task, _ = started(home)
    assert perform(setup, "codex", "disconnect") == "active_task"
    assert profiles.account(home.config.home,"codex")["mode"] == "host"
    home.subagents.cancel(task)
    settled(home,task)


def test_failed_install_keeps_original_cli(setup, tmp_path):
    executable(tmp_path / "bin/node","")
    executable(tmp_path / "bin/npm","sys.exit(1)")
    path = tmp_path / "bin/qwen"
    executable(path,"print('installed')")
    assert perform(setup, "qwen", "install") == "install_failed"
    assert profiles.program(setup.home,"qwen") == str(path)
    assert not list(profiles.root(setup.home,"qwen").glob(".install-*"))


def test_host_versions_without_login_have_terminal_fallback(home, setup, monkeypatch, tmp_path):
    executable(tmp_path / "bin/agy", """
if "--help" in sys.argv: print("Available subcommands:\\n  install\\n  --sandbox",file=sys.stderr)
else: Path("signed-in").touch()
""")
    assert perform(setup,"agy","login") == "manual"
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert cli.main(["--home",str(home.config.home),"cli-agents","login","agy"]) == 0
    assert (Path(profiles.managed_env(home.config.home,"agy")["HOME"])/"signed-in").exists()
    assert home.config.cli_agents == ["codex"]


def test_choices_are_fixed_before_contacting_service(home, setup, monkeypatch, tmp_path):
    executable(tmp_path/"bin/qwen","")
    with pytest.raises(agent_setup.SetupError):
        setup.handle({"name": "other", "action": "install"})
    with pytest.raises(agent_setup.SetupError):
        setup.handle({"name":"claude","action":"run"})
    monkeypatch.setattr(agent_setup,"_check_key",lambda *a: pytest.fail("unexpected request"))
    assert perform(setup,"qwen","login",provider="custom",model="model",key="test-value") == "invalid"
    assert perform(setup,"qwen","login",provider="openai",model="../invalid",key="test-value") == "invalid"
    assert not (profiles.root(home.config.home,"qwen")/profiles.ACCOUNT).exists()


def test_api_is_explicit_and_never_grants_full_access(home, tmp_path):
    server = create_server(home, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever,args=(0.01,),daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/api/connections/agents"
        body = json.dumps({"action":"check","name":"opencode","full":True}).encode()
        headers = {"Content-Type":"application/json"}
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(urllib.request.Request(url, body, headers))
        assert err.value.code == 403
        headers["X-Anima-Setup"] = "1"
        with urllib.request.urlopen(urllib.request.Request(url,body,headers)) as r:
            assert r.headers["Cache-Control"] == "no-store"
            assert json.load(r)["ticket"]
        assert not home.config.cli_agents_full_access
    finally:
        server.shutdown()
        server.server_close()


def test_shutdown_stops_login_and_drops_temporary_profile(setup, tmp_path):
    executable(tmp_path / "bin/codex", CODEX)
    answer = poll(setup, "codex", setup.handle({"action": "login", "name": "codex"}), "url")
    setup.close()
    assert not setup.jobs["codex"].thread.is_alive()
    assert not setup.jobs["codex"].prompt
    with pytest.raises(agent_setup.SetupError, match="expired"):
        setup.handle({"name": "codex", "action": "poll", "ticket": answer["ticket"]})
    assert not list(profiles.root(setup.home, "codex").glob("profile-*"))


def test_rejected_new_key_does_not_replace_working_profile(setup, tmp_path, monkeypatch):
    executable(tmp_path / "bin/qwen", "")
    def check(provider, key):
        if provider == "openai":
            raise urllib.error.HTTPError("https://api.openai.com", 401, "private failure detail", {}, None)
        return "verified"
    monkeypatch.setattr(agent_setup, "_check_key", check)
    assert perform(setup, "qwen", "login", provider="dashscope", key="working-example", model="first") == "verified"
    assert perform(setup, "qwen", "login", provider="openai", key="second-example", model="second") == "rejected"
    env = profiles.managed_env(setup.home, "qwen")
    assert env["OPENAI_API_KEY"] == "working-example" and env["OPENAI_MODEL"] == "first"
    assert env["OPENAI_BASE_URL"].startswith("https://dashscope-intl.aliyuncs.com/")
    assert len(list(profiles.root(setup.home, "qwen").glob("profile-*"))) == 1


def test_google_install_stays_in_runtime_and_does_not_change_account(setup, tmp_path, monkeypatch):
    import io

    class Vendor:
        def open(self, url, timeout):
            assert url == "https://antigravity.google/cli/install.sh"
            return io.BytesIO(b'#!/bin/bash\nmkdir -p "$HOME/.local/bin"\n'
                              b'printf "#!/bin/sh\\necho version\\n" > "$HOME/.local/bin/agy"\n'
                              b'chmod 700 "$HOME/.local/bin/agy"\n')
    monkeypatch.setattr(agent_setup, "_http_opener", lambda url, block_redirects: Vendor())
    assert perform(setup, "agy", "install") == "installed"
    assert profiles.program(setup.home, "agy") == str(profiles.root(setup.home, "agy") / "runtime/.local/bin/agy")
    assert not (tmp_path / "account/.local/bin/agy").exists()
    assert profiles.account(setup.home, "agy")["mode"] == "host"


def test_failed_status_never_publishes_native_profile(setup, tmp_path):
    executable(tmp_path / "bin/claude", "sys.exit(1 if 'status' in sys.argv else 0)")
    assert perform(setup, "claude", "login") == "signin_failed"
    assert profiles.account(setup.home, "claude")["mode"] == "host"
    assert not list(profiles.root(setup.home, "claude").glob("profile-*"))


def test_auth_prompts_are_provider_specific():
    assert not agent_setup._prompt("agy", "https://claude.ai/oauth/authorize?s=foo")
    assert not agent_setup._prompt("claude", "https://claude.ai.example.org/authorize")
    assert not agent_setup._prompt("codex", "https://auth.openai.com/codex/device")
    assert not agent_setup._prompt("codex", "https://auth.openai.com/other\nABCD-12345")
    prompt = agent_setup._prompt("codex", "\033[1mhttps://auth.openai.com/codex/device\033[0m\n   VV77-RJ2T\n")
    assert prompt == {"url": "https://auth.openai.com/codex/device", "device": "VV77-RJ2T"}


def test_host_check_and_task_share_the_selected_profile(home, setup, tmp_path, monkeypatch):
    picked = str(tmp_path / "chosen")
    monkeypatch.setenv("CODEX_HOME", picked)
    home.config.mutate(lambda c: setattr(c, "cli_agents_env", ["CODEX_HOME"]))
    executable(tmp_path / "bin/codex", f"""
assert "OPENAI_API_KEY" not in os.environ
if os.getenv("CODEX_HOME") != {picked!r}: sys.exit(1)
print("selected")
""")
    assert perform(setup, "codex", "check") == "verified"
    task, folder = started(home)
    assert settled(home, task)["status"] == "done"
    assert (folder / "answer.txt").read_text().strip() == "selected"


def test_recheck_remembers_signed_out_until_login_is_confirmed(setup, tmp_path):
    folder = profiles.root(setup.home, "codex", create=True)
    profile = folder / ("profile-" + "a" * 32)
    profile.mkdir()
    profiles.publish(setup.world.store, setup.home, "codex", {"mode": "native", "profile": profile.name})
    executable(tmp_path / "bin/codex", 'sys.exit(0 if Path("session").exists() else 1)')
    assert perform(setup, "codex", "check") == "signed_out"
    assert connections.overview(setup.world.config)["agents"]["codex"]["checked"] is False
    (profile / "session").touch()
    assert perform(setup, "codex", "check") == "verified"
    assert connections.overview(setup.world.config)["agents"]["codex"]["checked"] is None
    assert not (profile / ".signed-out").exists()


def test_repair_keeps_profile_and_publishes_only_a_working_install(setup, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_setup, "_check_key", lambda *_: "verified")
    host = tmp_path / "bin/qwen"
    executable(host, "")
    assert perform(setup, "qwen", "login", provider="openai", key="sample-key", model="model") == "verified"
    folder = profiles.root(setup.home, "qwen")
    runtime = folder / "runtime"
    runtime.mkdir()
    (runtime / "old").touch()
    assert not profiles.describe(setup.home, "qwen")["installed"]
    executable(tmp_path / "bin/node", "")
    executable(tmp_path / "bin/npm", "sys.exit(1)")
    assert perform(setup, "qwen", "repair") == "install_failed"
    assert (runtime / "old").exists()
    executable(tmp_path / "bin/npm", """
target = Path("node_modules/.bin/qwen")
target.parent.mkdir(parents=True)
target.write_text("#!/bin/sh\\nexit 0\\n")
target.chmod(0o700)
""")
    assert perform(setup, "qwen", "install") == "installed"
    assert profiles.program(setup.home, "qwen") == str(profiles.binary(runtime, "qwen"))
    assert not (runtime / "old").exists()
    assert not list(folder.glob(".previous-*"))
    assert perform(setup, "qwen", "check") == "verified"
    host.unlink()
    profiles.binary(runtime, "qwen").unlink()
    assert perform(setup, "qwen", "disconnect") == "off"
    assert not list((folder / ".credentials").glob("*.bin"))


@pytest.mark.parametrize("mode", ["off", "host"])
def test_profile_metadata_is_only_valid_for_managed_accounts(mode, setup):
    folder = profiles.root(setup.home, "codex", create=True)
    spare = folder / ("profile-" + "b" * 32)
    spare.mkdir()
    (folder / profiles.ACCOUNT).write_text(json.dumps({"mode": mode, "profile": spare.name}))
    with pytest.raises(ValueError):
        profiles.publish(setup.world.store, setup.home, "codex", {"mode": "off"})
    assert spare.is_dir()


def test_cancelled_task_keeps_its_profile_until_settled(home, setup):
    folder = profiles.root(setup.home, "codex", create=True)
    profile = folder / ("profile-" + "c" * 32)
    profile.mkdir()
    profiles.publish(home.store, setup.home, "codex", {"mode": "terminal", "profile": profile.name})
    with home.store.tx() as c:
        sid = c.execute("INSERT INTO background_tasks(being_id,goal,mode,model,status,started_at) "
                        "VALUES ('primary','sample','cli','codex','cancelled','now')").lastrowid
        home.store.kv_set(f"cli_agent:{sid}", {"folder": "sample"})
    assert perform(setup, "codex", "disconnect") == "active_task"
    assert profile.exists()
    with home.store.tx() as c:
        c.execute("DELETE FROM kv WHERE key=?", (f"cli_agent:{sid}",))
    assert perform(setup, "codex", "disconnect") == "off"
    assert not profile.exists()


def test_rejected_profile_blocks_new_tasks_until_a_successful_check(home, setup, monkeypatch, tmp_path):
    executable(tmp_path / "bin/qwen", 'print("ok")')
    monkeypatch.setattr(agent_setup, "_check_key", lambda *_: "verified")
    home.config.mutate(lambda c: setattr(c, "cli_agents", ["qwen"]))
    assert perform(setup, "qwen", "login", provider="openai", key="sample-key", model="model") == "verified"

    def rejected(*args):
        raise urllib.error.HTTPError("https://example.invalid", 401, "rejected", {}, None)

    monkeypatch.setattr(agent_setup, "_check_key", rejected)
    assert perform(setup, "qwen", "check") == "rejected"
    assert not home.cli_agents.start(being_id="primary", agent="qwen", goal="hello")["ok"]
    assert not home.store.query("SELECT id FROM background_tasks WHERE mode='cli'")
    with pytest.raises(ValueError, match="Sign in"):
        profiles.managed_env(setup.home, "qwen")
    monkeypatch.setattr(agent_setup, "_check_key", lambda *_: "verified")
    assert perform(setup, "qwen", "check") == "verified"
    task, _ = started(home, agent="qwen")
    assert settled(home, task)["status"] == "done"


def test_cleanup_after_disconnect_can_be_retried_after_restart(home, setup, monkeypatch):
    folder = profiles.root(setup.home, "codex", create=True)
    profile = folder / ("profile-" + "d" * 32)
    profile.mkdir()
    (profile / "session").touch()
    profiles.publish(home.store, setup.home, "codex", {"mode": "native", "profile": profile.name})
    with monkeypatch.context() as m:
        def locked(*args, **kwargs):
            raise PermissionError()
        m.setattr(profiles.shutil, "rmtree", locked)
        assert perform(setup, "codex", "disconnect") == "cleanup_pending"
        assert profiles.describe(setup.home, "codex")["cleanup"]
        assert profiles.account(setup.home, "codex")["mode"] == "off"
    other = agent_setup.AgentSetup(home)
    try:
        assert perform(other, "codex", "cleanup") == "cleaned"
        assert not profiles.describe(setup.home, "codex")["cleanup"] and not profile.exists()
    finally:
        other.close()


def test_parallel_terminal_login_wins_over_slow_web_check(home, setup, monkeypatch, tmp_path):
    executable(tmp_path / "bin/qwen", 'Path("session").touch()')
    monkeypatch.setattr("builtins.input", lambda _: "y")
    checking, resume = threading.Event(), threading.Event()

    def verify(*args):
        checking.set()
        assert resume.wait(10)
        return "verified"

    monkeypatch.setattr(agent_setup, "_check_key", verify)
    answer = setup.handle({"name": "qwen", "action": "login", "provider": "openai", "key": "sample-key", "model": "model"})
    try:
        assert checking.wait(5)
        assert cli.main(["--home", str(setup.home), "cli-agents", "login", "qwen"]) == 0
    finally:
        resume.set()
    assert poll(setup, "qwen", answer)["result"] == "changed"
    info = profiles.account(setup.home, "qwen")
    assert info["mode"] == "terminal"
    assert (profiles.root(setup.home, "qwen") / info["profile"] / "session").exists()


def test_terminal_checks_native_session_before_switch(home, setup, monkeypatch, tmp_path):
    profile = profiles.root(setup.home, "claude", create=True) / ("profile-" + "e" * 32)
    profile.mkdir()
    profiles.publish(home.store, setup.home, "claude", {"mode": "native", "profile": profile.name})
    executable(tmp_path / "bin/claude", 'sys.exit(1 if "status" in sys.argv else 0)')
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert cli.main(["--home", str(setup.home), "cli-agents", "login", "claude"]) == 1
    assert profiles.account(setup.home, "claude")["profile"] == profile.name and profile.exists()


def test_cancelled_reinstall_preserves_running_version(setup, tmp_path):
    original = profiles.binary(profiles.root(setup.home, "codex", create=True) / "runtime", "codex")
    executable(original, 'print("old")')
    before = original.read_bytes()
    executable(tmp_path / "bin/node", "")
    started_path = tmp_path / "started"
    executable(tmp_path / "bin/npm", f"Path({str(started_path)!r}).touch(); time.sleep(30)")
    answer = setup.handle({"action": "repair", "name": "codex"})
    until(started_path.exists)
    setup.handle({"action": "cancel", "name": "codex", "ticket": answer["ticket"]})
    assert poll(setup, "codex", answer)["result"] == "cancelled"
    assert original.read_bytes() == before
    assert not list(profiles.root(setup.home, "codex").glob(".install-*"))


@pytest.fixture
def mac(setup, monkeypatch):
    monkeypatch.setattr(profiles, "_MAC", True)
    def probe(env):
        assert env["HOME"] == os.environ["HOME"]
        assert "ANIMA_SECRET_KEY_FILE" not in env and "OPENAI_API_KEY" not in env
    monkeypatch.setattr(profiles, "_check_keychain", probe)
    return setup


@pytest.mark.parametrize("name", ["agy", "claude", "codex"])
def test_mac_session_survives_login_check_and_keeper(mac, home, tmp_path, name):
    executable(tmp_path / "bin" / name, f"""
assert Path.home() == Path({os.environ['HOME']!r})
assert 'ANIMA_SECRET_KEY_FILE' not in os.environ and 'OPENAI_API_KEY' not in os.environ
profile = Path(os.environ["XDG_CONFIG_HOME"]).parent
assert profile.name.startswith('profile-') and profile != Path.home()
if {name!r} == "claude":
    assert Path(os.environ["CLAUDE_CONFIG_DIR"]) == profile / ".claude"
if {name!r} == "codex":
    assert Path(os.environ["CODEX_HOME"]) == profile / ".codex"
    assert sys.argv[1:3] == ["-c", 'cli_auth_credentials_store="keyring"']
if "--help" in sys.argv:
    print("Available subcommands:\\n  login  Sign in\\n  --sandbox")
elif "--status" in sys.argv or "status" in sys.argv:
    if not (profile / "session").exists():
        print("Error: not signed in; run 'agy login' to sign in")
        sys.exit(1)
elif "login" in sys.argv:
    (profile / "session").touch()
else:
    assert "--no-server" not in sys.argv and (profile / "session").is_file()
    print("session ok")
""")
    assert perform(mac, name, "login", confirm_mac_session=True) == "verified"
    assert perform(mac, name, "check") == "verified"
    assert profiles.describe(mac.home, name)["mac_keychain"]
    home.config.mutate(lambda c: setattr(c, "cli_agents", [name]))
    task, folder = started(home, agent=name)
    assert settled(home, task)["status"] == "done"
    assert "session ok" in (folder / "answer.txt").read_text()
    assert perform(mac, name, "disconnect") == "off"
    assert not list(profiles.root(mac.home, name).glob("profile-*"))


def test_mac_agy_reuses_session_only_after_confirmation(mac, tmp_path, monkeypatch):
    called = tmp_path / "called"
    executable(tmp_path / "bin/agy", f"""
Path({str(called)!r}).touch()
if "--help" not in sys.argv and "--status" not in sys.argv: sys.exit(2)
""")
    assert profiles.describe(mac.home, "agy")["shared_login"]
    for value in (None, "true", 1, False):
        assert perform(mac, "agy", "login", confirm_mac_session=value) == "mac_consent"
    monkeypatch.setattr("builtins.input", lambda _: "n")
    assert cli.main(["--home", str(mac.home), "cli-agents", "login", "agy"]) == 1
    assert not called.exists()
    assert perform(mac, "agy", "login", confirm_mac_session=True) == "verified"
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert cli.main(["--home", str(mac.home), "cli-agents", "login", "agy"]) == 0
    assert profiles.account(mac.home, "agy")["mac_keychain"]


def test_mac_agy_unavailable_is_not_signed_out(mac, tmp_path):
    attempted = tmp_path / "login"
    executable(tmp_path / "bin/agy", f"""
if "--status" in sys.argv:
    if Path({str(tmp_path / 'offline')!r}).exists():
        print("Error: could not verify saved credentials: network unavailable")
        sys.exit(1)
elif "--help" not in sys.argv:
    Path({str(attempted)!r}).touch()
""")
    assert perform(mac, "agy", "login", confirm_mac_session=True) == "verified"
    before = profiles.account(mac.home, "agy")
    (tmp_path / "offline").touch()
    assert perform(mac, "agy", "check") == "unavailable"
    assert perform(mac, "agy", "login", confirm_mac_session=True) == "mac_unavailable"
    assert profiles.account(mac.home, "agy") == before
    assert profiles.managed_env(mac.home, "agy") and not attempted.exists()


@pytest.mark.parametrize("name,filename", [("codex", ".codex/auth.json"), ("claude", ".claude/.credentials.json")])
def test_mac_file_fallback_not_adopted(mac, tmp_path, name, filename):
    executable(tmp_path / "bin" / name, f"""
path = Path({filename!r})
path.parent.mkdir(exist_ok=True)
path.write_text("test-only")
""")
    assert perform(mac, name, "login") == "keychain"
    assert profiles.account(mac.home, name) == {"mode": "host"}
    assert not list(profiles.root(mac.home, name).glob("profile-*"))


def test_mac_unavailable_keeps_legacy_session(mac, tmp_path, monkeypatch):
    name = "claude"
    folder = profiles.root(mac.home, name, create=True) / ("profile-" + "0" * 32)
    folder.mkdir()
    original = {"mode": "native", "profile": folder.name}
    profiles.publish(mac.world.store, mac.home, name, original)
    called = tmp_path / "called"
    executable(tmp_path / "bin" / name, f'Path({str(called)!r}).touch()')
    def blocked(env):
        raise profiles.KeychainUnavailable("unavailable")
    monkeypatch.setattr(profiles, "_check_keychain", blocked)
    assert perform(mac, name, "login") == "keychain"
    assert profiles.managed_env(mac.home, name)["HOME"] == str(folder)
    assert not called.exists()


@pytest.mark.parametrize("name", ["claude", "agy", "codex", "qwen", "opencode"])
def test_install_environment_and_key_profiles_stay_private_on_mac(mac, tmp_path, name):
    stage = tmp_path / "stage"
    stage.mkdir()
    assert profiles.profile_env(name, stage)["HOME"] == str(stage)
    if name in profiles.KEYS:
        assert profiles.session_env(name, stage, profiles.new_session(name, stage))["HOME"] == str(stage)
        assert not profiles.describe(mac.home, name)["shared_login"]


def test_agent_network_preserves_plain_proxy_but_no_credentials(monkeypatch, mac, tmp_path):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1,::1")
    monkeypatch.setenv("HTTP_PROXY", "http://example.test/secret")
    monkeypatch.setenv("http_proxy", "http://name:secret@proxy.example:8080")
    monkeypatch.setenv("https_proxy", "https://proxy.example?token=secret")
    for env in (profiles.setup_proxies(), profiles.session_env("agy", tmp_path, profiles.new_session("agy", tmp_path))):
        assert env["HTTPS_PROXY"] == "http://proxy.example:8080"
        assert env["no_proxy"] == "localhost,127.0.0.1,::1"
        assert not {"HTTP_PROXY", "http_proxy", "https_proxy"}.intersection(env)
    assert "HTTPS_PROXY" not in profiles.host_env(mac.world.config)
    assert "HTTPS_PROXY" not in profiles.clean_env()


def test_no_default_keychain_never_attempts_login(setup, tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "_MAC", True)
    def missing(args, **kwargs):
        assert args == ["/usr/bin/security", "default-keychain"]
        assert kwargs["env"]["HOME"] == os.environ["HOME"]
        return profiles.subprocess.CompletedProcess(args, 1, b'')
    monkeypatch.setattr(profiles.subprocess, "run", missing)
    called = tmp_path / "called"
    executable(tmp_path / "bin/agy", f'Path({str(called)!r}).touch()')
    assert perform(setup, "agy", "login", confirm_mac_session=True) == "keychain"
    assert not called.exists()
    assert not list(profiles.root(setup.home, "agy").glob("profile-*"))


@pytest.mark.parametrize("version,standalone", [("1.19.6", False), ("opencode v2.2.5", True)])
def test_opencode_uses_the_installed_runner_once(setup, home, monkeypatch, tmp_path, version, standalone):
    executable(tmp_path / "bin/opencode", f"""
if "--version" in sys.argv:
    assert "OPENAI_API_KEY" not in os.environ
    print({version!r})
else:
    assert sys.argv[1] == "run" and "--auto" in sys.argv
    assert ("--standalone" in sys.argv) == {standalone}
    assert os.environ["OPENAI_API_KEY"] == "test-key"
    Path("started").touch(exist_ok=False)
    print("ok")
""")
    monkeypatch.setattr(agent_setup, "_check_key", lambda *_: "verified")
    assert perform(setup, "opencode", "login", provider="openai", key="test-key", model="model") == "verified"
    home.config.mutate(lambda c: (setattr(c, "cli_agents", ["opencode"]), setattr(c, "cli_agents_full_access", ["opencode"])))
    task, folder = started(home, agent="opencode")
    assert settled(home, task)["status"] == "done"
    assert (folder / "work/started").exists()


def test_mac_disconnect_needs_another_confirmation(mac, tmp_path):
    executable(tmp_path / "bin/agy", 'print("ok")')
    assert perform(mac, "agy", "disconnect") == "off"
    assert perform(mac, "agy", "host") == "mac_consent"
    assert profiles.account(mac.home, "agy")["mode"] == "off"
    assert perform(mac, "agy", "login", confirm_mac_session=True) == "verified"


def test_mac_login_reserves_session_and_releases_on_cancel(mac, tmp_path, home):
    executable(tmp_path / "bin/agy", """
if "--status" in sys.argv:
    print("Error: not signed in")
    sys.exit(1)
if "login" in sys.argv:
    print("https://accounts.google.com/o/oauth2/v2/auth?state=a", flush=True)
    time.sleep(20)
""")
    home.config.mutate(lambda c: setattr(c, "cli_agents", ["agy"]))
    reply = poll(mac, "agy", mac.handle({"name": "agy", "action": "login", "confirm_mac_session": True}), "url")
    attempt = home.cli_agents.start(being_id="primary", agent="agy", goal="test")
    assert not attempt["ok"] and "setup" in attempt["error"]
    assert not home.store.query("SELECT id FROM background_tasks WHERE mode='cli'")
    with pytest.raises(SystemExit, match="already in progress"):
        cli.main(["--home", str(mac.home), "cli-agents", "login", "agy"])
    mac.handle({"action":"cancel", "name":"agy", "ticket":reply["ticket"]})
    assert poll(mac, "agy", reply)["result"] == "cancelled"
    assert perform(mac, "agy", "disconnect") == "off"


def test_mac_busy_session_does_not_begin_terminal_login(mac, home, tmp_path, monkeypatch):
    executable(tmp_path / "bin/agy", "print('ok')")
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("unexpected sign-in"))
    with home.store.tx() as c:
        sid = c.execute("INSERT INTO background_tasks(being_id,goal,mode,model,status,started_at) "
                        "VALUES ('primary','sample','cli','agy','running','now')").lastrowid
    try:
        assert perform(mac, "agy", "login", confirm_mac_session=True) == "active_task"
        with pytest.raises(SystemExit, match="current agent task"):
            cli.main(["--home", str(mac.home), "cli-agents", "login", "agy"])
    finally:
        with home.store.tx() as c:
            c.execute("UPDATE background_tasks SET status='cancelled', ended_at='now' WHERE id=?", (sid,))


@pytest.mark.parametrize("reason", ["cancel", "revoke"])
def test_opencode_probe_rechecks_permission_before_running(setup, home, tmp_path, reason):
    executable(tmp_path / "bin/opencode", """
if "--version" in sys.argv:
    Path("probing").touch()
    while not Path("resume").exists(): time.sleep(0.03)
    print("1.19.6")
else:
    Path("started").touch()
    print("unexpected")
""")
    home.config.mutate(lambda c: (setattr(c, "cli_agents", ["opencode"]), setattr(c, "cli_agents_full_access", ["opencode"])))
    task, folder = started(home, agent="opencode")
    until((folder / "work/probing").exists)
    if reason == "cancel":
        home.subagents.cancel(task)
    else:
        home.config.mutate(lambda c: setattr(c, "cli_agents_full_access", []))
    (folder / "work/resume").touch()
    assert settled(home, task)["status"] == "cancelled"
    assert not (folder / "work/started").exists()


@pytest.mark.parametrize("during", ["status", "task"])
def test_new_file_fallback_during_refresh_can_recover(mac, home, tmp_path, during):
    executable(tmp_path / "bin/claude", f"""
if Path({str(tmp_path / 'fallback')!r}).exists():
    private = Path(os.environ["CLAUDE_CONFIG_DIR"])
    private.mkdir(exist_ok=True)
    (private / ".credentials.json").write_text("test-only")
print("answer")
""")
    assert perform(mac, "claude", "login") == "verified"
    credentials = Path(profiles.managed_env(mac.home, "claude")["CLAUDE_CONFIG_DIR"]) / ".credentials.json"
    flag = tmp_path / "fallback"
    flag.touch()
    if during == "status":
        assert perform(mac, "claude", "check") == "keychain"
    else:
        home.config.mutate(lambda c: setattr(c, "cli_agents", ["claude"]))
        task, _ = started(home, agent="claude")
        assert settled(home, task)["status"] == "failed"
    assert not credentials.exists()
    flag.unlink()
    assert perform(mac, "claude", "check") == "verified"
    credentials.write_text("preexisting")
    assert perform(mac, "claude", "check") == "reconnect"
    assert credentials.read_text() == "preexisting"
