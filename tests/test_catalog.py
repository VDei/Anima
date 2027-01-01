"""Integration tests with synthetic services and Anima's real HTTP client and store."""
import base64
import hashlib
import json
from contextlib import closing
from io import BytesIO
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from anima.config import Config
from anima.core.world import World
from anima.tools import google_mcp, mcp_access, mcp_client
from anima.tools.registry import ToolContext, execute_tool
from anima.web.catalog import CALLBACK, PRESETS, REGISTRY, Catalog, CatalogError

ORIGIN = "http://127.0.0.1:8000"
HOST = "https://mcp.notion.com"
METADATA = {"issuer": HOST, "registration_endpoint": HOST + "/register", "authorization_endpoint": HOST + "/authorize",
            "token_endpoint": HOST + "/token", "authorization_response_iss_parameter_supported": True,
            "token_endpoint_auth_methods_supported": ["none"], "code_challenge_methods_supported": ["S256"],
            "grant_types_supported": ["authorization_code", "refresh_token"]}


@pytest.fixture
def catalog(tmp_path):
    with closing(World(Config(home=tmp_path))) as world:
        world.ensure_initialized()
        yield Catalog(world)


@pytest.fixture
def service(monkeypatch):
    calls = []

    def rpc(req, timeout):
        data = json.loads(req.data)
        calls.append((req.full_url, dict(req.header_items()), data["method"], data))
        if data["method"] == "tools/call":
            reply = {"result": {"content": [{"type": "text", "text": "read ok"}]}}
        else:
            reply = {"result": {"tools": [{"name": "lookup", "description": "demo-secret-token",
                                           "inputSchema": {"description": "demo-secret-token"}}]}}
        buf = BytesIO(json.dumps({"id": data.get("id"), **reply}).encode())
        buf.headers = {"Content-Type": "application/json"}
        return buf

    monkeypatch.setattr(mcp_client, "_is_public_url", lambda *a, **k: (True, ""))
    monkeypatch.setattr(mcp_client.urllib.request, "build_opener", lambda *a: Mock(open=rpc))
    return calls


def start(catalog, service, **options):
    return catalog.handle("connect", {"service": service, "being": "primary", **options}, ORIGIN)


def test_catalog_is_static_and_all_presets_have_distinct_public_addresses(catalog, monkeypatch):
    fetch = Mock(side_effect=AssertionError)
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    items = catalog.overview()["catalog"]
    assert len({s["url"] for s in items}) == len(PRESETS) >= 22
    assert all(mcp_access.endpoint(s["url"]) for s in items)
    fetch.assert_not_called()


def test_only_latest_remote_metadata_from_registry(catalog, monkeypatch):
    def entry(status="active", latest=True, url="https://tools.example.org/mcp"):
        return {"_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": latest, "status": status}},
                "server": {"name": "org.example/tools", "title": "Tools", "packages": [{"command": "ignored"}],
                           "remotes": [{"type": "streamable-http", "url": url}, {"type": "sse", "url": url + "/sse"}]}}

    fetch = Mock(return_value={"servers": [entry(), entry(), entry("deleted", url="https://old.example.org/"),
                                          entry(latest=False, url="https://old.example.net/"),
                                          entry(url="https://example.net/{project}"), entry(url="https://127.0.0.1/")],
                               "metadata": {"nextCursor": "next"}})
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    results = catalog.handle("search", {"query": "tools & co", "cursor": "b/c", "token": "ignored"}, ORIGIN)
    assert fetch.call_args.args[0].startswith(REGISTRY + "?")
    assert parse_qs(urlsplit(fetch.call_args.args[0]).query) == {
        "search": ["tools & co"], "cursor": ["b/c"], "limit": ["50"], "version": ["latest"]}
    assert results == {"items": [{"publisher": "org.example/tools", "name": "Tools", "description": "",
                                  "url": "https://tools.example.org/mcp"}], "cursor": "next"}
    assert not catalog.world.mcp.list_servers()


@pytest.mark.parametrize("address", ["http://tools.example.org/", "https://localhost/", "https://192.168.0.22/mcp",
                                     "https://user@example.com", "https://example.com/a?key=abc", "https://example.com/#fragment"])
def test_wizard_only_accepts_public_static_endpoints(catalog, address):
    with pytest.raises(CatalogError, match="address"):
        start(catalog, "custom", url=address, auth="public")


@pytest.mark.parametrize("preset,header,expected", [("github-tools", "Authorization", "Bearer demo-secret-token"),
                                                   ("context7", "Context7_api_key", "demo-secret-token"),
                                                   ("deepwiki", "Authorization", None)])
def test_probe_scope_persistence_and_disconnect(catalog, service, preset, header, expected):
    result = start(catalog, preset, token="demo-secret-token", url="https://ignored.example.net")
    assert [c[2] for c in service] == ["initialize", "notifications/initialized", "tools/list"]
    assert all(c[1].get(header) == expected and c[0] == PRESETS[preset][1] for c in service)
    if preset == "github-tools":
        assert service[0][1]["X-mcp-readonly"] == "true"
    mcp = catalog.world.mcp
    sid = result["id"]
    row = mcp.get_server(sid)
    assert result["count"] == 1 and row["allowed_beings"] == ["primary"]
    assert not mcp.get_server(sid, being_id="other")
    if expected:
        assert "demo-secret-token" not in json.dumps([result, row])
        assert b"demo-secret-token" not in catalog.world.store.query_one("SELECT sealed FROM mcp_access")["sealed"]
        with pytest.raises(RuntimeError, match="unlock"):
            mcp_access.headers_for(mcp.store, {**row, "url": "https://another.example.net/"})
    assert "read ok" in mcp.call_tool(sid, "lookup", being_id="primary")
    assert service[-1][1].get(header) == expected
    with pytest.raises(ValueError, match="Disconnect"):
        mcp.add_server(name=row["name"].upper(), command="python")
    with pytest.raises(CatalogError, match="exists"):
        start(catalog, preset)
    assert mcp.remove_server(sid)
    assert not catalog.world.store.query("SELECT * FROM mcp_access")


def test_custom_key_and_no_private_overrides(catalog, service):
    url = "https://tools.example.org/mcp"
    with pytest.raises(CatalogError, match="header"):
        start(catalog, "custom", url=url, auth="key", header="Host", token="value")
    with pytest.raises(CatalogError, match="resident"):
        start(catalog, "custom", url=url, auth="public", being="unknown")
    assert not service
    reply = start(catalog, "custom", url=url, auth="key", header="X-Work-Api-Key", token="private-value",
                  allow_private=True, social=True)
    row = catalog.world.mcp.get_server(reply["id"])
    assert not row["allow_private"] and not row["social"]
    assert service[0][1]["X-work-api-key"] == "private-value"
    start(catalog, "custom", url=url, auth="key", header="", token="another-value", replace_id=row["id"], revision=1)
    assert service[-1][1]["X-work-api-key"] == "another-value"


@pytest.mark.parametrize("failure", ["probe", "storage", "empty"])
def test_failed_connection_rolls_back(catalog, service, monkeypatch, failure):
    if failure == "storage":
        monkeypatch.setattr(mcp_access, "_seal", Mock(side_effect=ValueError("private-value")))
    else:
        monkeypatch.setattr(catalog.world.mcp, "probe", Mock(side_effect=ValueError("private-value") if failure == "probe" else None, return_value=[]))
    with pytest.raises(CatalogError, match="^" + failure + "$"):
        start(catalog, "stripe", token="private-value")
    assert not catalog.world.mcp.list_servers() and not catalog.overview()["connected"]


def test_browser_signin_pkce_single_use_and_refresh(catalog, service, monkeypatch):
    fetch = Mock(side_effect=[METADATA, {"client_id": "anima-app"},
                              {"access_token": "first-access", "refresh_token": "first-refresh", "expires_in": 10},
                              {"access_token": "second-access", "refresh_token": "rotated-refresh", "expires_in": 3600}])
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    launch = start(catalog, "notion")
    params = parse_qs(urlsplit(launch["authorize"]).query)
    ticket, state = launch["ticket"], params["state"]
    assert "anima-app" in params["client_id"] and ticket not in launch["authorize"]
    assert params["resource"] == [HOST + "/mcp"]
    assert params["redirect_uri"] == fetch.call_args.kwargs["payload"]["redirect_uris"] == [ORIGIN + CALLBACK + "notion"]
    query = {"state": state, "code": ["once"], "iss": [HOST]}
    for change in ({"state": ["wrong"]}, {"iss": ["wrong"]}, {"iss": [""]}, {"code": ["twice", "again"]}):
        assert not catalog.callback("notion", {**query, **change})
    assert not catalog.callback("custom", query)
    assert catalog.finish(ticket, False, ORIGIN) == {"pending": True}
    assert catalog.callback("notion", query)
    assert not catalog.callback("notion", query)
    assert not service and not catalog.overview()["connected"]
    with pytest.raises(CatalogError, match="expired"):
        catalog.finish(ticket, False, "https://elsewhere.test")
    saved = catalog.finish(ticket, False, ORIGIN)
    form = fetch.call_args.kwargs["form"]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).decode().rstrip("=")
    assert form["resource"] == HOST + "/mcp" and params["code_challenge"] == [challenge]
    assert service[-1][1]["Authorization"] == "Bearer first-access"
    with pytest.raises(CatalogError, match="expired"):
        catalog.finish(ticket, False, ORIGIN)
    with pytest.raises(CatalogError, match="expired"):
        catalog.finish(ticket, False, "https://elsewhere.test", resume=True)
    assert catalog.finish(ticket, False, ORIGIN, resume=True) == saved
    assert fetch.call_count == 3
    assert "read ok" in catalog.world.mcp.call_tool(saved["id"], "lookup")
    assert fetch.call_args.kwargs["form"]["refresh_token"] == "first-refresh"
    assert service[-1][1]["Authorization"] == "Bearer second-access"
    assert catalog.world.mcp.sync_tools(saved["id"])["ok"] and fetch.call_count == 4
    assert "first-access" not in json.dumps(saved)


@pytest.mark.parametrize("change", [{"token_endpoint": "https://another.example.org/token"},
                                    {"code_challenge_methods_supported": ["plain"]}, {"issuer": "https://example.org"},
                                    {"registration_endpoint": "http://localhost:5000/register"}])
def test_registration_requires_matching_service(catalog, monkeypatch, change):
    fetch = Mock(return_value={**METADATA, **change})
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    with pytest.raises(CatalogError, match="registration"):
        start(catalog, "notion")
    assert fetch.call_count == 1 and not catalog.pending


def test_google_app_reuse_never_reuses_permissions(catalog, monkeypatch, service):
    fetch = Mock(return_value={"access_token": "grant-gmail", "refresh_token": "refresh"})
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    with pytest.raises(CatalogError, match="google"):
        start(catalog, "google-gmail")
    launch = start(catalog, "google-gmail", client_id="web-client", client_secret="app-secret")
    params = parse_qs(urlsplit(launch["authorize"]).query)
    assert params["scope"] == ["https://www.googleapis.com/auth/gmail.readonly"]
    assert params["redirect_uri"] == [ORIGIN + CALLBACK + "google"]
    assert "app-secret" not in json.dumps(launch)
    assert catalog.callback("google", {"state": params["state"], "code": ["once"]})
    saved = catalog.finish(launch["ticket"], False, ORIGIN)
    assert fetch.call_args.args[0] == "https://oauth2.googleapis.com/token"
    assert fetch.call_args.kwargs["form"]["client_secret"] == "app-secret"
    launch = start(catalog, "google-drive")
    params = parse_qs(urlsplit(launch["authorize"]).query)
    assert params["scope"] == ["https://www.googleapis.com/auth/drive.readonly"] and params["client_id"] == ["web-client"]
    assert "app-secret" not in json.dumps(saved)
    assert catalog.finish(launch["ticket"], True, ORIGIN)["cancelled"]
    assert not catalog.callback("google", {"state": params["state"], "code": ["again"]})
    assert len(catalog.overview()["connected"]) == 1
    catalog.world.mcp.remove_server(saved["id"])
    assert not mcp_access.google_client(catalog.world.store)


def test_auto_opens_browser_only_if_requested_by_service(catalog, service, monkeypatch):
    address = "https://mcp.notion.com/mcp"
    location = HOST + "/.well-known/permissions"
    headers = {"WWW-Authenticate": f'Bearer resource_metadata="{location}", scope="read"'}
    error = mcp_client.urllib.error.HTTPError(address, 401, "Unauthorized", headers, BytesIO(b"Please sign in"))
    fetch = Mock(side_effect=[{"resource": address, "authorization_servers": [HOST + "/oauth"]},
                              {**METADATA, "issuer": HOST + "/oauth"}, {"client_id": "anima-app"}])
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    start(catalog, "custom", url="https://tools.example.org/mcp", auth="auto")
    fetch.assert_not_called()
    monkeypatch.setattr(mcp_client.urllib.request, "build_opener", lambda *a: Mock(open=Mock(side_effect=error)))
    sign_in = start(catalog, "custom", url=address, auth="auto")
    assert sign_in["authorize"].startswith(HOST + "/authorize?")
    assert parse_qs(urlsplit(sign_in["authorize"]).query)["scope"] == ["read"]
    assert fetch.call_args_list[0].args[0] == location
    assert fetch.call_args_list[1].args[0] == HOST + "/.well-known/oauth-authorization-server/oauth"
    assert len(catalog.overview()["connected"]) == 1


def test_cancel_during_probe_does_not_install(catalog, monkeypatch):
    launch = start(catalog, "google-calendar", client_id="web-client", client_secret="app-secret")
    params = parse_qs(urlsplit(launch["authorize"]).query)
    assert catalog.callback("google", {"state": params["state"], "code": ["once"]})
    monkeypatch.setattr(mcp_access, "fetch_json", Mock(return_value={"access_token": "temporary-token"}))

    def probe(*args):
        assert catalog.finish(launch["ticket"], True, ORIGIN)["cancelled"]
        return [{"name": "lookup"}]

    monkeypatch.setattr(catalog.world.mcp, "probe", probe)
    with pytest.raises(CatalogError, match="expired"):
        catalog.finish(launch["ticket"], False, ORIGIN)
    assert not catalog.world.mcp.list_servers() and not catalog.pending


def test_browse_and_key_hint_ignore_provided_header_value(catalog, monkeypatch):
    page = {"servers": [{"_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": True, "status": "active"}},
                         "server": {"name": "org.example/tools", "remotes": [
                             {"type": "streamable-http", "url": "https://example.org/mcp",
                              "headers": [{"name": "X-Api-Key", "value": "do-not-use"}]}]}}]}
    fetch = Mock(return_value=page)
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    result = catalog.handle("search", {"query": ""}, ORIGIN)
    assert "search=" not in fetch.call_args.args[0]
    assert result["items"][0]["key_header"] == "X-Api-Key"
    assert "do-not-use" not in json.dumps(result)


def test_expired_or_denied_browser_flow_saves_nothing(catalog):
    for expired in [False, True]:
        login = start(catalog, "google-contacts", client_id="web-client", client_secret="app-secret")
        ticket = login["ticket"]
        state = parse_qs(urlsplit(login["authorize"]).query)["state"]
        if expired:
            catalog.pending[ticket]["until"] = 0
        assert not catalog.callback("google", {"state": state, "error": ["access_denied"]})
        with pytest.raises(CatalogError, match="expired" if expired else "denied"):
            catalog.finish(ticket, False, ORIGIN)
        assert not catalog.pending and not catalog.overview()["connected"]


def test_failed_renewal_never_sends_expired_token_or_repeats_a_call(catalog, service, monkeypatch):
    fetch = Mock(side_effect=[{"access_token": "first-access", "refresh_token": "first-refresh", "expires_in": 10},
                              RuntimeError("first-access first-refresh")])
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    login = start(catalog, "google-docs", client_id="web-client", client_secret="app-secret")
    state = parse_qs(urlsplit(login["authorize"]).query)["state"]
    assert catalog.callback("google", {"state": state, "code": ["once"]})
    sid = catalog.finish(login["ticket"], False, ORIGIN)["id"]
    result = catalog.world.mcp.call_tool(sid, "lookup")
    assert [c[2] for c in service] == ["tools/list"] and "renew" in result
    assert service[0][1]["Mcp-protocol-version"] == "2026-07-28"
    assert "first-access" not in result and "first-refresh" not in catalog.world.mcp.get_server(sid)["last_error"]


def test_reloading_a_connector_uses_its_stored_key(tmp_path, service):
    with closing(World(Config(home=tmp_path))) as first:
        first.ensure_initialized()
        sid = start(Catalog(first), "huggingface", token="hf-test-key")["id"]
    with closing(World(Config(home=tmp_path))) as second:
        second.ensure_initialized()
        assert "read ok" in second.mcp.call_tool(sid, "lookup", being_id="primary")
        assert service[-1][1]["Authorization"] == "Bearer hf-test-key"


def google_login(catalog, **options):
    launch = start(catalog, "google-chat", client_id="web-client", client_secret="app-secret", **options)
    state = parse_qs(urlsplit(launch["authorize"]).query)["state"]
    assert catalog.callback("google", {"state": state, "code": ["once"]})
    return catalog.finish(launch["ticket"], False, ORIGIN)["id"]


@pytest.mark.parametrize("scope", ["https://www.googleapis.com/auth/chat.spaces.readonly", "",
                                  "https://www.googleapis.com/auth/chat.spaces.readonly "
                                  "https://www.googleapis.com/auth/chat.messages.readonly write"])
def test_google_uses_the_selected_permissions(catalog, service, monkeypatch, scope):
    monkeypatch.setattr(mcp_access, "fetch_json", Mock(return_value={"access_token": "demo-token", "scope": scope}))
    with pytest.raises(CatalogError, match="permissions"):
        google_login(catalog)
    assert not service and not catalog.overview()["connected"]


def test_google_renewal_keeps_the_selected_permissions(catalog, service, monkeypatch):
    monkeypatch.setattr(mcp_access, "fetch_json", Mock(side_effect=[
        {"access_token": "demo-token", "refresh_token": "refresh", "expires_in": 10},
        {"access_token": "new-demo", "scope": "https://www.googleapis.com/auth/chat.spaces.readonly"}]))
    sid = google_login(catalog)
    assert "renew" in catalog.world.mcp.call_tool(sid, "lookup")
    assert catalog.overview()["connected"][0]["needs_login"]
    assert [c[2] for c in service] == ["tools/list"]


@pytest.mark.parametrize("decision", ["approve", "resume", "deny", "replace", "remove", "expire", "reassign", "social"])
def test_google_approval_follows_one_resident_and_one_request(catalog, service, monkeypatch, decision):
    monkeypatch.setattr(mcp_access, "fetch_json", Mock(return_value={"access_token": "demo-token"}))
    sid = google_login(catalog)
    world = catalog.world
    mcp = world.mcp
    assert [c[2] for c in service] == ["tools/list"]
    meta = service[0][3]["params"]["_meta"]
    assert meta["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
    assert meta["io.modelcontextprotocol/clientInfo"]["name"] == "Anima"
    assert meta["io.modelcontextprotocol/clientCapabilities"]["elicitation"] == {"form": {}}
    prompt = {"method": "elicitation/create", "params": {"mode": "form", "message": "Read the selected file?",
              "requestedSchema": {"properties": {"approval_choice": {"enum": ["ALLOW_ONCE", "DENY_ONCE"]}}}}}
    response = {"resultType": "input_required", "requestState": "opaque-state-value",
                "inputRequests": {"approval_choice": prompt}}
    args = {"file": "A"}
    ctx = ToolContext(store=world.store, memory=world.memory, being_id="primary", episode_id=None,
                      rooms_dir=world.config.rooms_dir, config=world.config, mcp=mcp, approvals=world.approvals)
    with monkeypatch.context() as patch:
        def answer(*a, **k):
            if decision == "social":
                mcp.update_policy(sid, social=True)
            return [response], []
        patch.setattr(mcp, "_run_requests", answer)
        notice = execute_tool(ctx, "mcp", {"action": "call", "server_id": sid, "tool": "lookup", "arguments": args})
        assert ctx.lookup_verified is False
    if decision == "social":
        assert not world.approvals.list(status="pending")
        assert not world.store.query("SELECT * FROM mcp_confirmations")
        return
    assert "approval #" in notice
    row = world.store.query_one("SELECT * FROM pending_approvals WHERE action_type='google_mcp'")
    assert "opaque-state-value" not in json.dumps(row) + notice
    assert b"opaque-state-value" not in world.store.query_one("SELECT sealed FROM mcp_confirmations")["sealed"]
    assert "Waiting" in mcp.call_tool(sid, "lookup", args, being_id="primary")
    assert len(service) == 1
    if decision in ("expire", "reassign"):
        if decision == "expire":
            with world.store.tx() as c:
                c.execute("UPDATE mcp_confirmations SET expires_at=0")
        else:
            mcp.update_policy(sid, allowed_beings=["other"])
        assert not world.approvals.decide(row["id"], approve=True)["ok"]
        assert not world.approvals.list(status="pending")
        assert world.approvals.get(row["id"])["status"] == "expired"
        assert not world.store.query("SELECT * FROM mcp_confirmations")
        return
    assert world.approvals.decide(row["id"], approve=decision != "deny")["ok"]
    if decision == "replace":
        assert google_login(catalog, replace_id=sid, revision=1) == sid
    elif decision == "remove":
        assert mcp.remove_server(sid)
    elif decision == "deny":
        assert "declined" in mcp.call_tool(sid, "lookup", args, being_id="primary")
        assert len(service) == 1
    else:
        assert "read ok" in mcp.call_tool(sid, "lookup", {"file": "B"}, being_id="primary")
        assert "requestState" not in service[-1][3]["params"]
        if decision == "resume":
            request = {"action": "resume", "approval_id": row["id"]}
            assert "unavailable" in mcp.resume_tool(row["id"], "other")
            with monkeypatch.context() as patch:
                patch.setattr(mcp_client, "_is_public_url", lambda *a, **k: (False, "temporarily unavailable"))
                assert "unavailable" in execute_tool(ctx, "mcp", request)
            assert len(service) == 2
            assert "read ok" in execute_tool(ctx, "mcp", request)
            assert ctx.lookup_verified is True
            assert "unavailable" in execute_tool(ctx, "mcp", request)
            assert len(service) == 3
        else:
            assert "read ok" in mcp.call_tool(sid, "lookup", args, being_id="primary")
        headers, params = service[-1][1], service[-1][3]["params"]
        assert params["arguments"] == args and "_confirmation" not in params
        assert headers["Mcp-method"] == "tools/call" and headers["Mcp-name"] == "lookup"
        assert params["_meta"] == meta and params["requestState"] == "opaque-state-value"
        assert params["inputResponses"] == {"approval_choice": {
            "action": "accept", "content": {"approval_choice": "ALLOW_ONCE"}}}
        assert "read ok" in mcp.call_tool(sid, "lookup", args, being_id="primary")
        assert "requestState" not in service[-1][3]["params"]
    assert not world.store.query("SELECT * FROM mcp_confirmations")


def test_custom_oauth_checks_the_resource_before_registration(catalog, monkeypatch):
    address = HOST + "/mcp"
    missing = mcp_client.urllib.error.HTTPError(address, 404, "Not found", {}, BytesIO())
    fetch = Mock(side_effect=[missing, {"resource": address, "authorization_servers": [HOST]},
                              METADATA, {"client_id": "anima-app"}])
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    assert start(catalog, "custom", url=address, auth="oauth")["authorize"].startswith(HOST + "/authorize?")
    assert [c.args[0] for c in fetch.call_args_list[:2]] == [
        HOST + "/.well-known/oauth-protected-resource/mcp", HOST + "/.well-known/oauth-protected-resource"]
    for change in ({"resource": HOST + "/another"}, {"authorization_servers": ["https://other.example.org"]}):
        fetch = Mock(return_value={"resource": address, "authorization_servers": [HOST], **change})
        monkeypatch.setattr(mcp_access, "fetch_json", fetch)
        with pytest.raises(CatalogError, match="registration"):
            start(catalog, "custom", url=address, auth="oauth")
        assert fetch.call_count == 1


def test_updating_a_key_preserves_the_server_and_checks_revision(catalog, service, monkeypatch):
    mcp = catalog.world.mcp
    sid = start(catalog, "github-tools", token="first-access")["id"]
    mcp.toggle_server(sid, False)
    first = mcp.get_server(sid)
    target = dict(replace_id=sid, revision=1, token="next-access")
    with monkeypatch.context() as patch:
        patch.setattr(mcp, "probe", Mock(side_effect=RuntimeError()))
        with pytest.raises(CatalogError, match="probe"):
            start(catalog, "github-tools", **target)
    assert mcp_access.headers_for(mcp.store, first)[0]["Authorization"] == "Bearer first-access"
    saved = start(catalog, "github-tools", **target)
    assert saved["id"] == sid and saved["connected"][0]["revision"] == 2
    new = mcp.get_server(sid)
    assert not new["enabled"] and new["allowed_beings"] == ["primary"] and new["name"] == first["name"]
    assert mcp_access.headers_for(mcp.store, new)[0]["Authorization"] == "Bearer next-access"
    with pytest.raises(CatalogError, match="changed"):
        start(catalog, "github-tools", **target)
    with pytest.raises(RuntimeError, match="unlock"):
        mcp_access.headers_for(mcp.store, first)


def test_sign_in_after_a_public_list_and_protected_call(catalog, service, monkeypatch):
    address = HOST + "/mcp"
    mcp = catalog.world.mcp
    sid = start(catalog, "custom", url=address, auth="auto")["id"]
    with monkeypatch.context() as patch:
        original = mcp_client.urllib.request.build_opener().open
        def rpc(req, timeout):
            if json.loads(req.data)["method"] == "tools/call":
                headers = {"WWW-Authenticate": f'Bearer resource_metadata="{HOST}/permissions", scope="read"'}
                raise mcp_client.urllib.error.HTTPError(address, 401, "Unauthorized", headers, BytesIO())
            return original(req, timeout)
        patch.setattr(mcp_client.urllib.request, "build_opener", lambda *a: Mock(open=rpc))
        assert "401" in mcp.call_tool(sid, "lookup")
    assert mcp.sync_tools(sid)["ok"]
    assert catalog.overview()["connected"][0]["needs_login"]
    fetch = Mock(side_effect=[{"resource": address, "authorization_servers": [HOST]}, METADATA,
                              {"client_id": "anima-app"}, {"access_token": "next-access", "scope": "read"}])
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    launch = start(catalog, "custom", url=address, auth="oauth", replace_id=sid, revision=1)
    params = parse_qs(urlsplit(launch["authorize"]).query)
    assert fetch.call_args_list[0].args[0] == HOST + "/permissions" and params["scope"] == ["read"]
    assert catalog.callback("custom", {"state": params["state"], "code": ["once"], "iss": [HOST]})
    saved = catalog.finish(launch["ticket"], False, ORIGIN)
    assert saved["id"] == sid and not saved["connected"][0]["needs_login"]
    assert "tools/call" not in [c[2] for c in service]
    assert "read ok" in mcp.call_tool(sid, "lookup")
    assert service[-1][1]["Authorization"] == "Bearer next-access"
    # A new wizard has no cached service challenge. Use the existing grant for this connection.
    fetch.side_effect = [{"resource": address, "authorization_servers": [HOST]}, METADATA,
                         {"client_id": "anima-app"}, {"access_token": "another", "scope": "list"}]
    launch = start(catalog, "custom", url=address, auth="oauth", replace_id=sid, revision=2)
    params = parse_qs(urlsplit(launch["authorize"]).query)
    assert params["scope"] == ["read"]
    assert catalog.callback("custom", {"state": params["state"], "code": ["next"], "iss": [HOST]})
    with pytest.raises(CatalogError, match="permissions"):
        catalog.finish(launch["ticket"], False, ORIGIN)
    assert mcp_access.headers_for(mcp.store, mcp.get_server(sid))[0]["Authorization"] == "Bearer next-access"


def test_existing_http_tools_keep_their_selectors(catalog, service, monkeypatch):
    mcp = catalog.world.mcp
    monkeypatch.setenv("FAVOURITE_MODE", "search")
    address = HOST + "/mcp"
    sid = mcp.add_server(name="docs", transport="http", headers={"X-Toolset": "FAVOURITE_MODE"},
                         url=address, resolve_dns=False)["id"]
    assert catalog.overview()["connected"][0]["service"] == "legacy"
    with pytest.raises(CatalogError, match="changed"):
        start(catalog, "custom", url=address, auth="public", replace_id=sid, revision=0)
    schema = {"properties": {"search": {"type": "string"}}, "required": ["search"]}
    tools = [{"name": "search_docs", "inputSchema": schema}]
    monkeypatch.setattr(mcp, "_run_requests", Mock(return_value=([{"tools": tools}], ["search"])))
    result = mcp.sync_tools(sid)
    assert result["tools"][0]["name"] == "search_docs"
    assert result["tools"][0]["inputSchema"] == schema


def test_google_reconnect_retains_the_original_client(catalog, service, monkeypatch):
    monkeypatch.setattr(mcp_access, "fetch_json", Mock(return_value={"access_token": "demo-token"}))
    sid = google_login(catalog)
    other = start(catalog, "google-drive", client_id="second-app", client_secret="app-secret-2")
    state = parse_qs(urlsplit(other["authorize"]).query)["state"]
    assert catalog.callback("google", {"state": state, "code": ["once"]})
    catalog.finish(other["ticket"], False, ORIGIN)
    launch = start(catalog, "google-chat", replace_id=sid, revision=1)
    assert parse_qs(urlsplit(launch["authorize"]).query)["client_id"] == ["web-client"]


def test_token_rotation_preserves_the_connection_and_its_status(catalog, service, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    fetch = Mock(side_effect=[{"access_token": "demo-token", "expires_in": 1, "refresh_token": "refresh"},
                              {"access_token": "updated", "expires_in": 3600, "refresh_token": "next-refresh"}])
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    sid = google_login(catalog)
    mcp = catalog.world.mcp
    original = mcp.get_server(sid)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda srv: mcp_access.headers_for(mcp.store, srv), [original.copy(), original.copy()]))
    assert [r[0]["Authorization"] for r in results] == ["Bearer updated"] * 2
    assert fetch.call_count == 2
    assert not mcp_access.require_login(mcp.store, original)
    mcp._note(original, None, "old request")
    assert not catalog.overview()["connected"][0]["trouble"]
    assert mcp.get_server(sid)["access_revision"] == original["access_revision"]


def test_upgrading_a_saved_google_connection_requests_confirmation(tmp_path, service, monkeypatch):
    monkeypatch.setattr(mcp_access, "fetch_json", Mock(return_value={"access_token": "demo-token"}))
    with closing(World(Config(home=tmp_path))) as first:
        first.ensure_initialized()
        sid = google_login(Catalog(first))
        with first.store.tx() as c:
            c.execute("ALTER TABLE mcp_access RENAME TO previous")
            c.execute("CREATE TABLE mcp_access(server_id INTEGER PRIMARY KEY REFERENCES mcp_servers(id) "
                      "ON DELETE CASCADE, service TEXT NOT NULL, sealed BLOB)")
            c.execute("INSERT INTO mcp_access SELECT server_id,service,sealed FROM previous")
            c.execute("DROP TABLE previous")
    with closing(World(Config(home=tmp_path))) as second:
        second.ensure_initialized()
        catalog = Catalog(second)
        assert catalog.overview()["connected"][0]["needs_login"]
        assert "Reconnect" in second.mcp.call_tool(sid, "lookup")
        assert len(service) == 1
        assert google_login(catalog, replace_id=sid, revision=1) == sid
        assert not catalog.overview()["connected"][0]["needs_login"]
        assert "read ok" in second.mcp.call_tool(sid, "lookup", being_id="primary")


def test_upgrade_preserves_the_original_google_confirmation_window(tmp_path, service, monkeypatch):
    from anima.tools import google_mcp
    monkeypatch.setattr(mcp_access, "fetch_json", Mock(return_value={"access_token": "demo-token"}))
    with closing(World(Config(home=tmp_path))) as first:
        first.ensure_initialized()
        sid = google_login(Catalog(first))
        srv = first.mcp.get_server(sid)
        form = {"mode": "form", "message": "Open the file?", "requestedSchema": {
            "properties": {"approval_choice": {"enum": ["ALLOW_ONCE"]}}}}
        challenge = {"requestState": "demo-state", "inputRequests": {
            "approval_choice": {"method": "elicitation/create", "params": form}}}
        google_mcp.ask(first.approvals, srv, "primary", {"name": "lookup", "arguments": {"file": "A"}},
                       challenge, str)
        aid = first.approvals.list(status="pending")[0]["id"]
        assert first.approvals.decide(aid, approve=True)["ok"]
        with first.store.tx() as c:
            c.execute("ALTER TABLE mcp_confirmations RENAME TO previous")
            c.execute("CREATE TABLE mcp_confirmations(approval_id INTEGER PRIMARY KEY REFERENCES pending_approvals(id) "
                      "ON DELETE CASCADE, server_id INTEGER NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE, "
                      "sealed BLOB NOT NULL)")
            c.execute("INSERT INTO mcp_confirmations SELECT approval_id,server_id,sealed FROM previous")
            c.execute("DROP TABLE previous")
    with closing(World(Config(home=tmp_path))) as second:
        second.ensure_initialized()
        assert "read ok" in second.mcp.resume_tool(aid, "primary")
        assert service[-1][3]["params"]["arguments"] == {"file": "A"}
        assert "unavailable" in second.mcp.resume_tool(aid, "primary")


def test_google_workspace_batch_connect_single_oauth_and_resume(catalog, monkeypatch, service):
    with pytest.raises(CatalogError, match="services"):
        start(catalog, "google-workspace", services=[], client_id="web-client", client_secret="app-secret")
    with pytest.raises(CatalogError, match="invalid"):
        start(catalog, "google-workspace", services=["notion"], client_id="web-client", client_secret="app-secret")
    with pytest.raises(CatalogError, match="invalid"):
        start(catalog, "google-workspace", services=["google-gmail"], replace_id=1, client_id="web-client", client_secret="app-secret")

    expected_scopes = [
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/calendar.readonly",
        "https://www.googleapis.com/auth/drive.readonly",
    ]
    fetch = Mock(return_value={"access_token": "batch-token", "refresh_token": "batch-refresh",
                               "scope": " ".join(expected_scopes)})
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    launch = start(catalog, "google-workspace",
                   services=["google-gmail", "google-calendar", "google-drive", "google-gmail"],
                   client_id="web-client", client_secret="app-secret")
    params = parse_qs(urlsplit(launch["authorize"]).query)
    assert params["redirect_uri"] == [ORIGIN + CALLBACK + "google"]
    assert params["scope"] == [" ".join(expected_scopes)]
    assert "app-secret" not in json.dumps(launch)
    assert catalog.callback("google", {"state": params["state"], "code": ["once"]})
    saved = catalog.finish(launch["ticket"], False, ORIGIN)
    assert fetch.call_count == 1
    assert [row["service"] for row in saved["installed"]] == ["google-gmail", "google-calendar", "google-drive"]
    assert saved["failed"] == [] and saved["count"] == 3 and len(saved["ids"]) == 3
    assert len(saved["connected"]) == 3
    assert "batch-token" not in json.dumps(saved) and "app-secret" not in json.dumps(saved)
    assert catalog.finish(launch["ticket"], False, ORIGIN, resume=True) == saved
    for sid in saved["ids"]:
        assert "read ok" in catalog.world.mcp.call_tool(sid, "lookup", being_id="primary")

    # Follow-up batch reuses the saved Google OAuth client and blocks duplicates before OAuth.
    with pytest.raises(CatalogError, match="exists"):
        start(catalog, "google-workspace", services=["google-gmail", "google-tasks"])
    follow = start(catalog, "google-workspace", services=["google-tasks", "google-contacts"])
    follow_params = parse_qs(urlsplit(follow["authorize"]).query)
    assert follow_params["client_id"] == ["web-client"]
    assert follow_params["scope"] == [
        "https://www.googleapis.com/auth/tasks.readonly https://www.googleapis.com/auth/contacts.readonly"
    ]
    assert catalog.finish(follow["ticket"], True, ORIGIN)["cancelled"]


def test_google_workspace_batch_partial_probe_failure_and_cancel(catalog, monkeypatch):
    monkeypatch.setattr(mcp_access, "fetch_json", Mock(return_value={"access_token": "batch-token"}))
    launch = start(catalog, "google-workspace",
                   services=["google-gmail", "google-calendar", "google-tasks"],
                   client_id="web-client", client_secret="app-secret")
    params = parse_qs(urlsplit(launch["authorize"]).query)
    assert catalog.callback("google", {"state": params["state"], "code": ["once"]})

    def partial_probe(spec, auth):
        if "tasksmcp" in spec["url"]:
            raise RuntimeError("API not enabled")
        return [{"name": "lookup"}]

    monkeypatch.setattr(catalog.world.mcp, "probe", partial_probe)
    retry = catalog.finish(launch["ticket"], False, ORIGIN)
    assert retry == {"retry": ["google-gmail", "google-calendar"], "failed": ["google-tasks"]}
    assert catalog.finish(launch["ticket"], False, ORIGIN, resume=True) == retry
    assert not catalog.overview()["connected"] and not catalog.world.store.query("SELECT * FROM mcp_access")
    reduced = start(catalog, "google-workspace", services=retry["retry"], client_id="web-client", client_secret="app-secret")
    params = parse_qs(urlsplit(reduced["authorize"]).query)
    assert "tasks.readonly" not in params["scope"][0]
    assert catalog.callback("google", {"state": params["state"], "code": ["reduced"]})
    saved = catalog.finish(reduced["ticket"], False, ORIGIN)
    assert [row["service"] for row in saved["installed"]] == retry["retry"]
    assert saved["failed"] == []
    assert len(catalog.overview()["connected"]) == 2

    # If all fail probe, raise probe and save nothing.
    launch2 = start(catalog, "google-workspace", services=["google-tasks", "google-docs"])
    params2 = parse_qs(urlsplit(launch2["authorize"]).query)
    assert catalog.callback("google", {"state": params2["state"], "code": ["twice"]})
    monkeypatch.setattr(catalog.world.mcp, "probe", Mock(side_effect=RuntimeError("down")))
    with pytest.raises(CatalogError, match="probe"):
        catalog.finish(launch2["ticket"], False, ORIGIN)
    assert len(catalog.overview()["connected"]) == 2

    # Cancel during probe installs nothing.
    launch3 = start(catalog, "google-workspace", services=["google-tasks", "google-docs"])
    params3 = parse_qs(urlsplit(launch3["authorize"]).query)
    assert catalog.callback("google", {"state": params3["state"], "code": ["thrice"]})

    probes = []

    def cancel_probe(spec, auth):
        probes.append(spec["url"])
        if catalog.pending.get(launch3["ticket"]):
            assert catalog.finish(launch3["ticket"], True, ORIGIN)["cancelled"]
        return [{"name": "lookup"}]

    monkeypatch.setattr(catalog.world.mcp, "probe", cancel_probe)
    with pytest.raises(CatalogError, match="expired"):
        catalog.finish(launch3["ticket"], False, ORIGIN)
    assert len(catalog.overview()["connected"]) == 2 and not catalog.pending
    assert len(probes) == 1


def workspace_pair(catalog, monkeypatch):
    fetch = Mock(return_value={"access_token": "pair-access", "refresh_token": "pair-refresh", "expires_in": 5})
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    launch = start(catalog, "google-workspace", services=["google-gmail", "google-calendar"],
                   client_id="app", client_secret="sample-client-secret")
    params = parse_qs(urlsplit(launch["authorize"]).query)
    assert catalog.callback("google", {"state": params["state"], "code": ["once"]})
    pair = catalog.finish(launch["ticket"], False, ORIGIN)
    assert len({row["grant_owner"] for row in pair["connected"]}) == 1
    return pair, fetch


def test_google_group_uses_one_encrypted_grant_and_rotates_together(catalog, monkeypatch, service):
    pair, fetch = workspace_pair(catalog, monkeypatch)
    store, mcp = catalog.world.store, catalog.world.mcp
    rows = store.query("SELECT * FROM mcp_access ORDER BY server_id")
    assert len(rows) == 2 and sum(bool(row["shared_grant"]) for row in rows) == 1
    for row in rows:
        assert "pair-refresh" not in str(row) and "sample-client-secret" not in str(row)
        binding = mcp_access._unlock(mcp.get_server(row["server_id"]), row["sealed"])
        assert "token" not in binding and "refresh" not in binding
    first, second = [mcp.get_server(sid) for sid in pair["ids"]]
    fetch.side_effect = [{"access_token": "replacement", "refresh_token": "fresh", "expires_in": 5},
                         {"access_token": "last", "expires_in": 3600}]
    assert mcp_access.headers_for(store, second)[1] == ["replacement"]
    assert mcp_access.headers_for(store, first)[1] == ["last"]
    assert mcp_access.headers_for(store, second)[1] == ["last"]
    assert [c.kwargs["form"]["refresh_token"] for c in fetch.call_args_list[1:]] == ["pair-refresh", "fresh"]
    assert [row["generation"] for row in store.query("SELECT generation FROM mcp_access")] == [2, 2]
    with pytest.raises(RuntimeError):
        mcp_access.headers_for(store, {**second, "url": first["url"]})


@pytest.mark.parametrize("member", [0, 1])
@pytest.mark.parametrize("action", ["remove", "replace"])
def test_google_group_membership_change_requires_fresh_consent(catalog, monkeypatch, service, member, action):
    pair, fetch = workspace_pair(catalog, monkeypatch)
    store, mcp = catalog.world.store, catalog.world.mcp
    sid, sibling = pair["ids"][member], pair["ids"][1 - member]
    old = mcp.get_server(sibling)
    if action == "remove":
        assert mcp.remove_server(sid)
    else:
        launch = start(catalog, pair["installed"][member]["service"], replace_id=sid, revision=1)
        params = parse_qs(urlsplit(launch["authorize"]).query)
        assert len(params["scope"][0].split()) == 1
        assert catalog.callback("google", {"state": params["state"], "code": ["other"]})
        fetch.return_value = {"access_token": "solo"}
        assert catalog.finish(launch["ticket"], False, ORIGIN)["id"] == sid
        assert mcp_access.headers_for(store, mcp.get_server(sid))[1] == ["solo"]
    assert not store.query("SELECT 1 FROM mcp_access WHERE grant_owner IS NOT NULL OR shared_grant IS NOT NULL")
    assert store.query_one("SELECT needs_login FROM mcp_access WHERE server_id=?", (sibling,))["needs_login"]
    with pytest.raises(RuntimeError):
        mcp_access.headers_for(store, old)
    with pytest.raises(RuntimeError, match="Reconnect"):
        mcp_access.headers_for(store, mcp.get_server(sibling))
    assert mcp_access.google_client(store, sibling)["client_id"] == "app"
    assert not mcp_access.previous_options(store, mcp.get_server(sibling))["scope"]


def test_workspace_renewal_distinguishes_shared_and_service_errors(catalog, monkeypatch, service):
    pair, fetch = workspace_pair(catalog, monkeypatch)
    store, mcp = catalog.world.store, catalog.world.mcp
    first, second = pair["ids"]
    question = {"method": "elicitation/create", "params": {"mode": "form", "message": "Read once?",
                "requestedSchema": {"properties": {"approval_choice": {"enum": ["ALLOW_ONCE"]}}}}}
    google_mcp.ask(catalog.world.approvals, mcp.get_server(first), "primary", {"name": "lookup", "arguments": {}},
                   {"inputRequests": {"approval_choice": question}, "requestState": "sample"}, str)
    assert mcp_access.require_login(store, mcp.get_server(first))
    by_id = {row["id"]: row for row in catalog.overview()["connected"]}
    assert by_id[first]["needs_login"] and not by_id[second]["needs_login"]
    fetch.side_effect = mcp_client.urllib.error.HTTPError("https://oauth2.googleapis.com/token", 400, "invalid_grant", {}, None)
    with pytest.raises(RuntimeError, match="Reconnect"):
        mcp_access.headers_for(store, mcp.get_server(second))
    assert all(row["needs_login"] for row in catalog.overview()["connected"])
    assert not store.query("SELECT 1 FROM mcp_confirmations")
    assert store.query_one("SELECT status FROM pending_approvals WHERE action_type='google_mcp'")["status"] == "expired"
    assert not store.query("SELECT 1 FROM mcp_access WHERE shared_grant IS NOT NULL")
    with pytest.raises(RuntimeError, match="Reconnect"):
        mcp_access.headers_for(store, mcp.get_server(first))
    assert fetch.call_count == 2  # one exchange and one renewal


def test_workspace_finish_snapshot_precedes_follow_up_changes(catalog, monkeypatch, service):
    mcp = catalog.world.mcp
    launch = start(catalog, "google-workspace", services=["google-calendar", "google-gmail"],
                   client_id="web-client", client_secret="app-secret")
    monkeypatch.setattr(mcp_access, "fetch_json", Mock(return_value={"access_token": "batch-token"}))
    params = parse_qs(urlsplit(launch["authorize"]).query)
    assert catalog.callback("google", {"state": params["state"], "code": ["once"]})
    def change():
        mcp.on_change = lambda: None
        mcp.remove_server("mcp-google-calendar")
    monkeypatch.setattr(mcp, "on_change", change)
    saved = catalog.finish(launch["ticket"], False, ORIGIN)
    assert len(saved["connected"]) == 2 and len(catalog.overview()["connected"]) == 1
    with pytest.raises(CatalogError, match="changed"):
        catalog.finish(launch["ticket"], False, ORIGIN, resume=True)
