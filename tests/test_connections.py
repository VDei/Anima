"""Connections never need to return a key to the browser or contact a service on discovery."""

import imaplib
import json
import smtplib
import threading
import urllib.error
import urllib.request
from contextlib import closing
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest

from anima.config import Config
from anima.core.world import World
from anima.web import connections
from anima.web.server import create_server


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "_lookup_dotenv", lambda *_: "")
    for name in ("ANIMA_EMAIL_PASSWORD", "EMAIL_PASSWORD", "GOOGLE_TTS_API_KEY_3", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return Config(home=tmp_path, default_model="openai:main")


@pytest.fixture
def request_api(cfg):
    with closing(World(cfg)) as world:
        world.ensure_initialized()
        world.set_paused(True)
        with create_server(world, host="127.0.0.1", port=0) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            thread.start()

            def request(path, data=None, status=200):
                req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/{path}",
                                             data=json.dumps(data).encode() if data is not None else None,
                                             headers={"Content-Type": "application/json"})
                try:
                    answer = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5)
                except urllib.error.HTTPError as error:
                    answer = error
                with answer:
                    body = json.load(answer)
                    assert answer.code == status, body
                    return body

            try:
                yield request
            finally:
                server.shutdown()
                thread.join()


def test_save_check_replace_remove_and_reload(cfg, request_api, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "outside-value")
    with patch.object(connections, "_http_opener") as remote:
        info = request_api("connections")
        assert info["sources"]["anthropic"] == "external"
        assert set(info["agents"]) == set(connections.AGENTS)
        assert "outside-value" not in json.dumps(info)
        remote.assert_not_called()
    data = {"api_keys": {"anthropic": "private-one", "gemini": "private-two", "lmstudio": "private-local"},
            "email_app_password": "private-mail", "email_address": "someone@example.org", "email_imap_host": "imap.example.org",
            "google_tts_api_key": "private-tts", "google_tts_api_key_2": "private-tts-2", "google_tts_api_key_3": "private-tts-3",
            "browser_bridge_url": "http://127.0.0.1:8081", "browser_bridge_token": "private-bridge"}
    result = request_api("settings", data)
    state, info = request_api("state"), request_api("connections")
    assert "private-" not in json.dumps([result, state, info])
    assert state["email_password_configured"] and state["browser_bridge_url"] == data["browser_bridge_url"]
    for service in ("email", "anthropic", "gemini", "lmstudio", "google_tts", "google_tts_2", "google_tts_3", "browser"):
        assert info["sources"][service] == "saved"
    loaded = Config.load(cfg.home)
    assert loaded.get_email_password() == "private-mail"
    assert loaded.get_api_key("anthropic") == "private-one"
    assert loaded.get_google_tts_keys()[-1] == ("key3", "private-tts-3")
    assert loaded.get_browser_bridge_token() == "private-bridge"
    with patch.object(connections, "_check_key", return_value="verified") as check:
        assert request_api("connections/check", {"service": "anthropic", "secret": "draft"}) == {"result": "verified"}
        check.assert_called_once_with("anthropic", "draft")
        request_api("connections/check", {"service": "anthropic"})
        check.assert_called_with("anthropic", "private-one")
    request_api("settings", {"email_revision": state["email_revision"], "api_keys": {"gemini": "new-key"}, "remove_credentials": ["anthropic", "browser", "email", "google_tts_3"]})
    loaded = Config.load(cfg.home)
    assert not loaded.get_email_password() and not loaded.google_tts_api_key_3
    assert loaded.get_api_key("anthropic") == "outside-value" and loaded.get_api_key("gemini") == "new-key"
    assert loaded.get_api_key("lmstudio") == "private-local" and not loaded.browser_bridge_token
    assert request_api("connections")["sources"]["anthropic"] == "external"


@pytest.mark.parametrize("edits", [
    {"remove_credentials": "email"}, {"remove_credentials": ["unexpected"]}, {"remove_credentials": [{}]},
    {"remove_credentials": ["email"], "email_app_password": "second"},
    {"remove_credentials": ["openai"], "api_keys": {"openai": "second"}},
    {"email_app_password": "  "}, {"email_app_password": 123}, {"google_tts_api_key": "one\ntwo"},
    {"email_imap_port": "invalid"}, {"email_smtp_host": "smtp.example.org:70000"},
    {"browser_bridge_url": "https://user:password@example.org/test"},
])
def test_bad_changes_are_atomic(cfg, request_api, edits):
    old = cfg.ui_language
    request_api("settings", {**edits, "ui_language": "uk" if old == "en" else "en"}, 400)
    assert cfg.ui_language == old and not cfg.email_app_password


def test_failed_disk_write_restores_password_and_key(cfg, request_api):
    request_api("settings", {"email_app_password": "first", "api_keys": {"gemini": "previous"}})
    with patch.object(cfg, "save", side_effect=OSError("disk full")):
        request_api("settings", {"email_app_password": "replacement", "remove_credentials": ["gemini"]}, 500)
    assert cfg.get_email_password() == "first" and cfg.get_api_key("gemini") == "previous"


def test_changed_mail_account_needs_fresh_password(cfg, request_api):
    request_api("settings", {"email_app_password": "first", "email_address": "a@example.org", "email_imap_host": "imap.example.org"})
    with patch.object(connections, "_check_mail") as probe:
        for change in ({"email_imap_host": "other.example.org"}, {"email_username": "new"}, {"email_smtp_host": "smtp.example.org"}):
            assert request_api("connections/check", {"service": "email", **change}) == {"result": "reenter"}
            request_api("settings", change, 400)
        probe.assert_not_called()
    request_api("settings", {"email_revision": request_api("state")["email_revision"], "email_username": "new", "email_app_password": "second"})
    assert cfg.get_email_password() == "second" and cfg.email_username == "new"


@pytest.mark.parametrize("smtp, expected", [("", "inbox_only"), ("out.example.org:465", "verified"), ("out.example.org:587", "verified")])
def test_mail_check_has_no_side_effects(cfg, smtp, expected):
    with patch.object(imaplib, "IMAP4_SSL") as imap, patch.object(smtplib, "SMTP") as plain, patch.object(smtplib, "SMTP_SSL") as secure:
        inbox = imap.return_value
        inbox.select.return_value = ("OK", [])
        data = {"service": "email", "email_address": "me@example.org", "email_username": "me", "email_imap_host": "in.example.org:993",
                "email_smtp_host": smtp, "secret": "just-for-testing"}
        assert connections.check(cfg, data) == expected
        inbox.login.assert_called_once_with("me", "just-for-testing")
        inbox.select.assert_called_once_with("INBOX", readonly=True)
        inbox.logout.assert_called_once()
        inbox.fetch.assert_not_called()
        if smtp:
            mailer = (secure if smtp.endswith("465") else plain).return_value
            assert mailer.starttls.called == smtp.endswith("587")
            mailer.login.assert_called_once_with("me", "just-for-testing")
            mailer.sendmail.assert_not_called()
            mailer.close.assert_called_once()
        else:
            assert not plain.called and not secure.called
        assert not cfg.email_app_password


def test_mail_check_handles_auth_failure(cfg):
    with patch.object(imaplib, "IMAP4_SSL") as imap, patch.object(smtplib, "SMTP") as smtp:
        data = {"service": "email", "email_address": "a@example.org", "secret": "secret", "email_imap_host": "in.example.org",
                "email_smtp_host": "out.example.org"}
        imap.return_value.login.side_effect = imaplib.IMAP4.error("private detail")
        assert connections.check(cfg, data) == "imap_login"
        smtp.assert_not_called()
        imap.return_value.login.side_effect = None
        imap.return_value.select.return_value = ("OK", [])
        smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"private detail")
        assert connections.check(cfg, data) == "smtp_login"


@pytest.mark.parametrize("name", list(connections.CHECK_URLS))
def test_checks_use_fixed_destinations(cfg, name):
    key = "123456:example" if name == "telegram" else "example-key"
    with patch.object(connections, "_http_opener") as opener:
        result = MagicMock(status=200)
        result.read.return_value = b'{"usage":{"rolling":{"status":"ok"}}}' if name == "opencode_go" else b'{"ok":true,"data":["example"]}'
        opener.return_value.open.return_value.__enter__.return_value = result
        assert connections.check(cfg, {"service": name, "secret": key, "url": "https://other.invalid"}) == "verified"
        url = connections.CHECK_URLS[name].format(token=key)
        opener.assert_called_once_with(url, block_redirects=True)
        req = opener.return_value.open.call_args.args[0]
        assert req.get_method() == "GET" and req.full_url == url
        if name != "telegram":
            assert key not in url and any(key in v for v in req.headers.values())


def test_opencode_go_settings_to_catalog_and_back(cfg, request_api):
    from anima.providers.router import ModelRouter
    key = "test-go-key-1"
    model = {"id": "test-chat", "api": {"chat-completions": {}}, "go": {"training": False},
             "capabilities": {"tools": {"supported": True}}}
    with patch.object(ModelRouter, "_probe_local", return_value=([], [])), patch(
        "anima.providers.opencode_go.http_json", return_value={"data": [model, {**model, "id": "train", "go": {"training": True}}]}
    ) as public:
        assert request_api("connections")["sources"]["opencode_go"] == "none"
        request_api("models")
        public.assert_not_called()
        saved = request_api("settings", {"api_keys": {"opencode_go": key}})
        info = request_api("connections")
        assert info["sources"]["opencode_go"] == "saved"
        assert Config.load(cfg.home).get_api_key("opencode_go") == key
        assert key not in cfg.config_path.read_text()
        catalog = request_api("models")
        assert key not in json.dumps([saved, info, request_api("state"), catalog])
        assert [c["examples"] for c in catalog["cloud"] if c["provider"] == "opencode_go"] == [["opencode_go:test-chat"]]
        public.assert_called_once_with("https://opencode.ai/inference/go/v1/models", method="GET", timeout=6.0)
        request_api("settings", {"provider_urls": {"opencode_go": "https://example.test/"}}, 400)
        request_api("settings", {"embedding_model": "opencode_go:test-chat"}, 400)
        request_api("settings", {"remove_credentials": ["opencode_go"]})
        assert not Config.load(cfg.home).get_api_key("opencode_go")
        request_api("models")
        assert public.call_count == 1


def test_no_provider_error_or_custom_endpoint(cfg):
    with patch.object(connections, "_http_opener") as opener:
        cfg.providers["openai"] = {"base_url": "https://example.org"}
        assert connections.check(cfg, {"service": "openai", "secret": "draft"}) == "custom"
        assert connections.check(cfg, {"service": "email"}) == "missing"
        assert connections.check(cfg, {"service": "unknown"}) == "unsupported"
        opener.assert_not_called()
        for code, expected in [(401, "rejected"), (403, "permission"), (429, "limited"), (500, "unavailable")]:
            opener.return_value.open.side_effect = urllib.error.HTTPError("url", code, "hidden", {}, BytesIO(b"private"))
            assert connections.check(cfg, {"service": "gemini", "secret": "draft"}) == expected


def test_remote_chatgpt_only_accepts_current_redirect_once(request_api):
    # Simulate choosing Cancel at the provider. The local browser path can be
    # tested without a token exchange, an account, or an external request.
    from urllib.parse import parse_qs, urlparse
    start = request_api("chatgpt/connect", {"open_browser": False})
    params = parse_qs(urlparse(start["url"]).query)
    redirect = params["redirect_uri"][0]
    suffix = f"?error=access_denied&state={params['state'][0]}"
    for wrong in ("https://example.org/" + suffix, redirect + "?error=access_denied", None):
        assert request_api("chatgpt/redirect", {"url": wrong}) == {"accepted": False}
    assert request_api("chatgpt/redirect", {"url": redirect + suffix}) == {"accepted": True}
    assert request_api("chatgpt/redirect", {"url": redirect + suffix}) == {"accepted": False}
    request_api("chatgpt/disconnect", {})
    assert request_api("chatgpt/redirect", {"url": redirect + suffix}) == {"accepted": False}


def test_server_addresses_do_not_expose_embedded_credentials(cfg, request_api):
    cfg.providers["lmstudio"] = {"base_url": "https://private-value@example.org/v1"}
    cfg.searxng_url = "https://example.org/?token=private-value"
    cfg.browser_bridge_url = "https://example.org/path#private-value"
    cfg.save()
    state = request_api("state")
    assert "private-value" not in json.dumps(state)
    assert state["provider_urls"]["lmstudio"] == state["searxng_url"] == state["browser_bridge_url"] == ""


def test_removing_legacy_key_keeps_unrelated_entries(cfg, request_api):
    cfg.api_keys = {"github": "old-token", "google_tts": "old-tts", "gemini": "keep"}
    cfg.save()
    assert request_api("connections")["sources"]["github"] == "saved"
    request_api("settings", {"remove_credentials": ["github", "google_tts"]})
    assert Config.load(cfg.home).api_keys == {"gemini": "keep"}


def test_checked_password_cannot_follow_another_tab_to_a_different_mailbox(cfg, request_api):
    first = {"email_address": "a@example.org", "email_imap_host": "imap.example.org", "email_app_password": "old"}
    request_api("settings", first)
    version = request_api("state")["email_revision"]
    with patch.object(connections, "_check_mail", return_value="verified") as check:
        draft = {"service": "email", "secret": "draft", "email_revision": version}
        assert request_api("connections/check", draft)["result"] == "verified"
        other = Config.load(cfg.home)
        other.email_address = "b@example.org"
        other.email_app_password = "second"
        other.save()
        assert request_api("connections/check", draft)["result"] == "stale_mail"
        check.assert_called_once()
    for change in ({"email_app_password": "draft"}, {"remove_credentials": ["email"]}, {"email_username": "a"}):
        result = request_api("settings", {"email_revision": version, **change}, 409)
        assert result["error"] == "stale_mail"
    request_api("settings", {"email_app_password": "draft"}, 409)
    request_api("settings", {"web_enabled": False})
    latest = Config.load(cfg.home)
    assert latest.email_address == "b@example.org" and latest.get_email_password() == "second"
    current = request_api("state")["email_revision"]
    request_api("settings", {"email_revision": current, "email_app_password": "third"})
    assert current != request_api("state")["email_revision"]


def test_replacing_custom_port_changes_the_checked_and_saved_endpoint(cfg, request_api):
    cfg.email_smtp_port = 465
    cfg.email_smtp_host = "smtp.example.org"
    cfg.email_imap_host = "imap.example.org"
    cfg.email_address = "user@example.org"
    cfg.save()
    edit = {"email_revision": request_api("state")["email_revision"], "email_smtp_port": 587,
            "email_smtp_host": "smtp.example.org"}
    with patch.object(connections, "_check_mail", return_value="verified") as check:
        request_api("connections/check", {"service": "email", "secret": "demo", **edit})
        assert check.call_args.args[0][-1] == ("smtp.example.org", 587)
    request_api("settings", {"email_app_password": "demo", **edit})
    assert Config.load(cfg.home).email_smtp_port == 587


def test_hidden_server_addresses_can_be_reset_without_disclosing_them(cfg, request_api, monkeypatch):
    cfg.computer_use_remote_url = "https://example.org/?secret=hidden-value"
    cfg.providers["llamacpp"] = {"base_url": "https://example.org/?key=hidden-value"}
    cfg.save()
    monkeypatch.setenv("BROWSER_BRIDGE_URL", "https://example.org/?key=hidden-value")
    state = request_api("state")
    assert state["computer_use"]["remote_url"] == state["computer_use_remote_url"] == ""
    assert "hidden-value" not in json.dumps(state)
    assert set(state["hidden_addresses"]) == {"computer", "llamacpp"}
    assert "browser" in state["external_addresses"]
    for url in ("https://example.org/?secret=hidden-value", "https://hidden-value@example.org", "hidden-value"):
        response = request_api("settings", {"provider_urls": {"llamacpp": url}}, 400)
        assert "hidden-value" not in json.dumps(response)
    request_api("settings", {"provider_urls": {"llamacpp": ""}, "computer_use_remote_url": "localhost:8425"})
    state = request_api("state")
    assert state["hidden_addresses"] == [] and state["computer_use"]["remote_url"] == "localhost:8425"
    assert state["provider_urls"]["llamacpp"] == connections.PROVIDER_PRESETS["llamacpp"]["base_url"]


def test_local_model_key_change_retries_primary_even_without_url_edit(request_api):
    from anima.providers.router import ModelRouter
    for change in ({"api_keys": {"llamacpp": "replacement"}}, {"remove_credentials": ["llamacpp"]}):
        with patch.object(ModelRouter, "clear_resolved_url") as clear:
            request_api("settings", change)
            clear.assert_any_call("llamacpp")


def test_tts_duplicate_slots_are_checkable_even_when_rotation_deduplicates(cfg, request_api):
    cfg.google_tts_api_key = "same"
    cfg.api_keys["google_tts_3"] = "same"
    cfg.save()
    assert cfg.get_google_tts_keys() == [("key1", "same")]
    assert request_api("connections")["sources"]["google_tts_3"] == "saved"
    with patch.object(connections, "_check_key", return_value="verified") as check:
        assert request_api("connections/check", {"service": "google_tts_3"})["result"] == "verified"
        check.assert_called_once_with("google_tts_3", "same")
    request_api("settings", {"remove_credentials": ["google_tts_3"]})
    assert cfg.google_tts_slot(3) == "" and cfg.google_tts_slot(1) == "same"


def test_general_settings_cannot_add_opencode_without_its_own_grant(cfg, request_api):
    cfg.cli_agents = ["codex"]
    cfg.cli_agents_full_access = ["codex"]
    cfg.save()
    request_api("settings", {"cli_agents": ["opencode", "codex"]}, 400)
    assert cfg.cli_agents == ["codex"]
    cfg.cli_agents_full_access.append("opencode")
    cfg.save()
    request_api("settings", {"cli_agents": ["opencode", "codex"]})
    request_api("settings", {"cli_agents": ["codex"]})
    assert cfg.cli_agents_full_access == ["codex"]
    request_api("settings", {"cli_agents": ["opencode"]}, 400)


def test_catalog_routes_share_the_connection_lifecycle(request_api):
    from urllib.parse import parse_qs, urlencode, urlsplit

    from anima.tools import mcp_access
    from anima.tools.mcp_client import MCPManager

    info = request_api("connections")
    assert any(preset["id"] == "google-gmail" for preset in info["catalog"])
    assert info["connected"] == []
    path = "connections/catalog/"
    with patch.object(mcp_access, "fetch_json", return_value={"access_token": "private-token"}), \
            patch.object(MCPManager, "probe", return_value=[{"name": "lookup"}]):
        assert request_api(path + "connect", {"service": "other"}, 400) == {"error": "invalid"}
        login = request_api(path + "connect", {"service": "google-gmail", "being": "primary",
                                               "client_id": "anima-client", "client_secret": "app-secret"})
        query = parse_qs(urlsplit(login["authorize"]).query)
        ticket = {"ticket": login["ticket"]}
        assert request_api(path + "finish", ticket) == {"pending": True}
        callback = query["redirect_uri"][0] + "?" + urlencode({"state": query["state"][0], "code": "one-use"})
        req = urllib.request.Request(callback, headers={"Sec-Fetch-Site": "cross-site"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as response:
            assert response.headers["Cache-Control"] == "no-store" and b"one-use" not in response.read()
        result = request_api(path + "finish", ticket)
        assert result["count"] == 1
        assert request_api(path + "finish", ticket, 400) == {"error": "expired"}
        assert request_api("connections")["connected"] == result["connected"]
        exposed = json.dumps([request_api("state"), request_api("mcp"), result])
        assert all(secret not in exposed for secret in ("app-secret", "private-token", "one-use"))
        request_api(f"mcp/{result['id']}/delete", {})
        assert request_api("connections")["connected"] == []
