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
from anima.tools import mcp_access, mcp_client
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
        calls.append((req.full_url, dict(req.header_items()), data["method"]))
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
    reply = start(catalog, "custom", url=url, auth="key", header="X-Api-Key", token="private-value",
                  allow_private=True, social=True)
    row = catalog.world.mcp.get_server(reply["id"])
    assert not row["allow_private"] and not row["social"]
    assert service[0][1]["X-api-key"] == "private-value"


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
    error = mcp_client.urllib.error.HTTPError(address, 401, "Unauthorized", {}, BytesIO(b"Please sign in"))
    fetch = Mock(side_effect=[METADATA, {"client_id": "anima-app"}])
    monkeypatch.setattr(mcp_access, "fetch_json", fetch)
    start(catalog, "custom", url="https://tools.example.org/mcp", auth="auto")
    fetch.assert_not_called()
    monkeypatch.setattr(mcp_client.urllib.request, "build_opener", lambda *a: Mock(open=Mock(side_effect=error)))
    sign_in = start(catalog, "custom", url=address, auth="auto")
    assert sign_in["authorize"].startswith(HOST + "/authorize?")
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
    assert len(service) == 3 and "renew" in result
    assert "first-access" not in result and "first-refresh" not in catalog.world.mcp.get_server(sid)["last_error"]


def test_reloading_a_connector_uses_its_stored_key(tmp_path, service):
    with closing(World(Config(home=tmp_path))) as first:
        first.ensure_initialized()
        sid = start(Catalog(first), "huggingface", token="hf-test-key")["id"]
    with closing(World(Config(home=tmp_path))) as second:
        second.ensure_initialized()
        assert "read ok" in second.mcp.call_tool(sid, "lookup", being_id="primary")
        assert service[-1][1]["Authorization"] == "Bearer hf-test-key"
