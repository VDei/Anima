"""Round-trip checks with synthetic credentials and temporary vault keys."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from cryptography.fernet import Fernet

from anima import credentials
from anima.config import Config
from anima.providers.chatgpt import ChatGPTAuth


def test_legacy_config_and_oauth_migrate_on_write_then_rotate_independently(tmp_path):
    path = tmp_path / "config.json"
    old = {"email_app_password": "sample-mail-secret", "api_keys": {"gemini": "sample-model-secret"},
           "providers": {"custom": {"api_key": "sample-override-secret", "base_url": "https://example.org"}},
           "telegram_bot_token": "sample-bot-secret", "future_field": "keep"}
    auth = ChatGPTAuth(tmp_path)
    tokens = {"access_token": "sample-access-secret", "refresh_token": "sample-refresh-secret",
              "id_token": "sample-id-secret", "auth_epoch": 2}
    path.write_text(json.dumps(old))
    auth.auth_path.write_text(json.dumps(tokens))
    config = Config.load(tmp_path)
    assert config.get_api_key("custom") == "sample-override-secret"
    assert auth._load() == tokens
    assert json.loads(path.read_text()) == old
    config.save()
    auth._save(tokens)
    assert auth.status()["connected"] and auth._load() == tokens
    saved = Config.load(tmp_path)
    assert saved.get_email_password() == "sample-mail-secret"
    assert saved.get_api_key("gemini") == "sample-model-secret"
    assert saved.get_api_key("custom") == "sample-override-secret"
    assert saved.get_telegram_token() == "sample-bot-secret"
    assert "sample-" not in repr(saved)
    vault = tmp_path / ".credentials"
    assert len(list(vault.iterdir())) == 2
    for file in (path, auth.auth_path, *vault.iterdir()):
        assert b"sample-" not in file.read_bytes()
        if os.name == "posix":
            assert file.stat().st_mode & 0o777 == 0o600
    if os.name == "posix":
        assert vault.stat().st_mode & 0o777 == 0o700
    assert json.loads(path.read_text())["future_field"] == "keep"
    config.api_keys["gemini"] = "replacement"
    config.save()
    assert len(list(vault.glob("config-*.bin"))) == 1
    assert auth._load() == tokens
    with patch.object(auth, "_revoke_remote", return_value=(True, "")):
        auth.disconnect()
    assert not auth.status()["connected"] and not list(vault.glob("chatgpt_auth-*.bin"))
    assert Config.load(tmp_path).get_api_key("gemini") == "replacement"


def test_failed_json_commit_keeps_last_record_and_prior_in_memory_values(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path, github_token="original")
    cfg.save()
    before = cfg.config_path.read_bytes()
    files = set((tmp_path / ".credentials").iterdir())
    original = os.replace

    def replace(src, dst):
        if Path(dst) == cfg.config_path:
            raise OSError("no space")
        return original(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    result = cfg.mutate(lambda c: setattr(c, "github_token", "new"))
    assert not result["ok"] and cfg.github_token == "original"
    assert cfg.config_path.read_bytes() == before and set((tmp_path / ".credentials").iterdir()) == files
    assert Config.load(tmp_path).github_token == "original"


@pytest.mark.parametrize("failure", ["wrong", "missing", "corrupt", "permissions"])
def test_unavailable_key_or_record_never_replaces_working_data(tmp_path, monkeypatch, failure):
    cfg = Config(home=tmp_path, github_token="original")
    cfg.save()
    before = cfg.config_path.read_bytes()
    key = tmp_path / "other.key"
    if failure == "corrupt":
        next((tmp_path / ".credentials").glob("config-*.bin")).write_bytes(b"damaged")
    else:
        monkeypatch.setenv("ANIMA_SECRET_KEY_FILE", str(key))
        if failure != "missing":
            key.write_bytes(Fernet.generate_key())
            key.chmod(0o600)
        if failure == "permissions":
            if os.name == "nt":
                pytest.skip("POSIX mode")
            key.chmod(0o644)
            with pytest.raises(credentials.StorageError, match="0600"):
                credentials._cipher(create=True)
    with pytest.raises(credentials.StorageError):
        Config.load(tmp_path)
    with pytest.raises(credentials.StorageError):
        cfg.save()
    assert cfg.config_path.read_bytes() == before


def test_locked_oauth_storage_reports_unavailable_without_discarding_tokens(tmp_path, monkeypatch):
    auth = ChatGPTAuth(tmp_path)
    auth._save({"refresh_token": "example-refresh", "access_token": "example-access"})
    before = auth.auth_path.read_bytes()
    with monkeypatch.context() as m:
        m.setenv("ANIMA_SECRET_KEY_FILE", str(tmp_path / "missing.key"))
        status = auth.status()
        assert not status["connected"] and status["last_revoke_warning"]
        with pytest.raises(credentials.StorageError):
            auth.disconnect()
    assert auth.auth_path.read_bytes() == before and auth.status()["connected"]


def test_service_credential_precedes_platform_storage(tmp_path, monkeypatch):
    monkeypatch.delenv("ANIMA_SECRET_KEY_FILE")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    key = tmp_path / "anima.key"
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o400)
    with patch.object(credentials, "_platform_key", side_effect=AssertionError):
        Config(home=tmp_path, github_token="demo").save()
        assert Config.load(tmp_path).github_token == "demo"


def test_keychain_roundtrip_and_denied_access_have_no_plaintext_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("ANIMA_SECRET_KEY_FILE")
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "platform", "darwin")
    store = Mock()
    values = {}
    store.get_password.side_effect = lambda service, account: values.get((service, account))
    store.set_password.side_effect = lambda service, account, key: values.update({(service, account): key})
    monkeypatch.setitem(sys.modules, "keyring.backends.macOS", SimpleNamespace(Keyring=lambda: store))
    cfg = Config(home=tmp_path, email_app_password="demo")
    cfg.save()
    assert Config.load(tmp_path).email_app_password == "demo"
    store.set_password.assert_called_once()
    store.get_password.side_effect = RuntimeError("internal information")
    with pytest.raises(credentials.StorageError) as error:
        cfg.save()
    assert "internal information" not in str(error.value)
    assert not list(tmp_path.rglob("vault.key"))


@pytest.mark.skipif(os.name == "nt", reason="Linux fallback")
def test_private_linux_key_and_trial_config(tmp_path, monkeypatch):
    monkeypatch.delenv("ANIMA_SECRET_KEY_FILE")
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    cfg = Config(home=tmp_path / "home", github_token="example-token", api_keys={"gemini": "example-key"})
    cfg.save()
    key = tmp_path / ".config" / "anima" / "vault.key"
    assert key.stat().st_mode & 0o777 == 0o600 and Config.load(cfg.home).github_token == "example-token"
    for data in (cfg.to_dict(), json.loads(cfg.config_path.read_text())):
        safe = credentials.without_credentials(cfg.config_path, data)
        assert not safe["github_token"] and not safe["api_keys"]["gemini"]
        assert data["github_token"]


def test_keeper_can_refresh_revocation_without_unlocking_or_saving(tmp_path):
    cfg = Config(home=tmp_path, github_token="private", cli_agents=["codex"], server_mode=True)
    cfg.save()
    with patch.object(credentials, "_cipher", side_effect=AssertionError):
        policy = Config.load(tmp_path, agent_policy_only=True)
        assert not policy.github_token and not policy.api_keys and policy.cli_agents == ["codex"]
        with pytest.raises(OSError):
            policy.save()
    cfg.cli_agents = []
    cfg.save()
    with patch.object(credentials, "_cipher", side_effect=AssertionError):
        policy.refresh()
    assert not policy.cli_agents and Config.load(tmp_path).github_token == "private"


@pytest.mark.parametrize("filename,field", [("config.json", "github_token"), ("chatgpt_auth.json", "access_token")])
def test_overlapping_writes_never_remove_unpublished_records(tmp_path, monkeypatch, filename, field):
    path = tmp_path / filename
    credentials.write_document(path, {field: "first"})
    write = credentials._private_file

    def overlap(target, data, owner):
        if target == path:
            monkeypatch.setattr(credentials, "_private_file", write)
            credentials.write_document(path, {field: "second"})
            assert credentials.unseal(path, json.loads(path.read_text()))[field] == "second"
        write(target, data, owner)

    monkeypatch.setattr(credentials, "_private_file", overlap)
    credentials.write_document(path, {field: "third"})
    assert credentials.unseal(path, json.loads(path.read_text()))[field] == "third"


def test_interrupt_after_rename_preserves_the_committed_record(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path, github_token="original")
    cfg.save()
    replace = os.replace

    def interrupt(src, dst):
        replace(src, dst)
        if dst == cfg.config_path:
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", interrupt)
    cfg.github_token = "new"
    with pytest.raises(KeyboardInterrupt):
        cfg.save()
    assert Config.load(tmp_path).github_token == "new"


def test_oauth_read_failure_keeps_state_and_model_fallback_available(tmp_path, monkeypatch):
    from anima.providers.base import Reply
    from anima.providers.router import ModelRouter

    router = ModelRouter(Config(home=tmp_path))
    auth = router.chatgpt
    auth._save({"refresh_token": "example-refresh", "access_token": "example-access"})
    original = Path.read_text

    def denied(path, *args, **kwargs):
        if path == auth.auth_path:
            raise PermissionError("private detail")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", denied)
    status = auth.status()
    assert not status["connected"] and status["last_revoke_warning"] and "private detail" not in str(status)
    with pytest.raises(credentials.StorageError):
        auth.disconnect()
    with (patch("anima.providers.router._tcp_reachable", return_value=True),
          patch("anima.providers.router.complete_ollama", return_value=Reply(text="fallback")) as backup):
        answer, used = router.complete_with_failover(["chatgpt:primary", "ollama:small"], system="", messages=[])
    assert answer.text == "fallback" and used == "ollama:small"
    backup.assert_called_once()
