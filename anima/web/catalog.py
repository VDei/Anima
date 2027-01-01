"""Owner-initiated connections. The directory supplies metadata only."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import threading
import time
import urllib.error
from urllib.parse import urlencode, urlsplit

from ..tools import mcp_access as access
from . import mcp_oauth

REGISTRY = "https://registry.modelcontextprotocol.io/v0.1/servers"
CALLBACK = "/connect/return/"
GOOGLE = {
    "gmail": ("Gmail", "gmailmcp", "gmail.readonly"),
    "drive": ("Google Drive", "drivemcp", "drive.readonly"),
    "docs": ("Google Docs", "docsmcp", "documents.readonly"),
    "sheets": ("Google Sheets", "sheetsmcp", "spreadsheets.readonly"),
    "slides": ("Google Slides", "slidesmcp", "presentations.readonly"),
    "calendar": ("Google Calendar", "calendarmcp", "calendar.readonly"),
    "chat": ("Google Chat", "chatmcp", "chat.spaces.readonly chat.messages.readonly"),
    "tasks": ("Google Tasks", "tasksmcp", "tasks.readonly"),
    "contacts": ("Google Contacts", "people", "contacts.readonly"),
}
PRESETS = {
    "notion": ("Notion", "https://mcp.notion.com/mcp", "oauth"),
    "linear": ("Linear", "https://mcp.linear.app/mcp", "oauth"),
    "atlassian": ("Atlassian · Jira & Confluence", "https://mcp.atlassian.com/v2/mcp", "oauth"),
    "neon": ("Neon", "https://mcp.neon.tech/mcp", "oauth"),
    "sentry": ("Sentry", "https://mcp.sentry.dev/mcp", "oauth"),
    **{"google-" + k: (name, f"https://{host}.googleapis.com/mcp/v1", "google")
       for k, (name, host, _) in GOOGLE.items()},
    "github-tools": ("GitHub MCP", "https://api.githubcopilot.com/mcp/", "bearer"),
    "cloudflare": ("Cloudflare", "https://mcp.cloudflare.com/mcp", "bearer"),
    "stripe": ("Stripe", "https://mcp.stripe.com/", "bearer"),
    "huggingface": ("Hugging Face", "https://huggingface.co/mcp", "bearer"),
    "developer-knowledge": ("Google Developer Knowledge", "https://developerknowledge.googleapis.com/mcp", "key"),
    "context7": ("Context7", "https://mcp.context7.com/mcp", "key"),
    "aws-knowledge": ("AWS Knowledge", "https://knowledge-mcp.global.api.aws/", "public"),
    "langchain-docs": ("LangChain Docs", "https://docs.langchain.com/mcp", "public"),
    "cloudflare-docs": ("Cloudflare Docs", "https://docs.mcp.cloudflare.com/mcp", "public"),
    "deepwiki": ("DeepWiki", "https://mcp.deepwiki.com/mcp", "public"),
    "openai-docs": ("OpenAI Docs", "https://developers.openai.com/mcp", "public"),
    "ms-learn": ("Microsoft Learn", "https://learn.microsoft.com/api/mcp", "public"),
    "tavily-search": ("Tavily MCP", "https://mcp.tavily.com/mcp/", "public"),
    "exa": ("Exa", "https://mcp.exa.ai/mcp", "public"),
}


KEY_HEADER = re.compile(r"(?:[a-zA-Z0-9_-]+[-_])?(?:api[-_]?key|token|access[-_]token|auth[-_]token)", re.I | re.ASCII)


class CatalogError(Exception):
    """Only these short, local error codes may cross the UI boundary."""


def _text(value: object, size: int = 120) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value if ch.isprintable()).strip()[:size]


def search(query: str, cursor: str) -> dict:
    q = _text(query, 100)
    if not isinstance(query, str) or not isinstance(cursor, str) or len(cursor) > 2048:
        raise CatalogError("query")
    params = {"version": "latest", "limit": 50}
    if q:
        params["search"] = q
    if cursor:
        params["cursor"] = cursor
    page = access.fetch_json(REGISTRY + "?" + urlencode(params))
    items = {}
    for entry in page["servers"]:
        if not isinstance(entry, dict):
            continue
        metadata = entry.get("_meta")
        if not isinstance(metadata, dict) or not isinstance(entry.get("server"), dict):
            continue
        meta = metadata.get("io.modelcontextprotocol.registry/official") or {}
        if not isinstance(meta, dict) or meta.get("status") != "active" or not meta.get("isLatest"):
            continue
        server = entry.get("server") or {}
        publisher = _text(server.get("name"))
        if not isinstance(server.get("remotes"), list):
            continue
        for remote in server["remotes"]:
            if not isinstance(remote, dict) or remote.get("type") != "streamable-http":
                continue
            url = remote.get("url")
            if publisher and access.endpoint(url):
                items[url] = {"name": _text(server.get("title"), 80) or publisher, "publisher": publisher,
                              "url": url, "description": _text(server.get("description"), 250)}
                # Suggest only a header name. Registry values, packages and commands are never used.
                headers = remote.get("headers")
                if isinstance(headers, list) and len(headers) == 1 and isinstance(headers[0], dict):
                    header = _text(headers[0].get("name"), 80)
                    if KEY_HEADER.fullmatch(header):
                        items[url]["key_header"] = header
    return {"items": list(items.values())[:50], "cursor": _text((page.get("metadata") or {}).get("nextCursor"), 2048)}


def _redirect(origin: str, service: str) -> str:
    if not re.fullmatch(r"https://[a-zA-Z0-9._-]+(?::\d+)?|http://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?", origin):
        raise CatalogError("origin")
    return origin + CALLBACK + service


class Catalog:
    def __init__(self, world):
        self.world = world
        self.lock = threading.Lock()
        self.pending: dict[str, dict] = {}
        self.completed: dict[str, tuple] = {}

    def overview(self) -> dict:
        entries = self.world.store.query(
            "SELECT COALESCE(a.service, 'legacy') AS service, s.id, s.name, s.url, s.enabled, "
            "s.last_error != '' OR COALESCE(a.needs_login,0) AS trouble, a.needs_login, "
            "COALESCE(a.revision,0) AS revision, a.method, a.grant_owner, "
            "(s.allow_private=0 AND s.env_keys='[]' AND s.headers='{}') AS editable "
            "FROM mcp_servers s LEFT JOIN mcp_access a ON a.server_id=s.id "
            "WHERE s.transport='http' ORDER BY s.name")
        return {"catalog": [{"id": key, "name": name, "url": url, "auth": auth}
                            for key, (name, url, auth) in PRESETS.items()],
                "connected": [row for row in entries if access.endpoint(row["url"])]}

    def handle(self, action: str, data: dict, origin: str) -> dict:
        if action == "search":
            return search(data.get("query"), data.get("cursor", ""))
        if action == "connect":
            return self.connect(data, origin)
        if action in ("finish", "cancel"):
            return self.finish(data.get("ticket"), action == "cancel", origin, resume=data.get("resume") is True)
        raise CatalogError("invalid")

    def _replacement(self, sid: int, revision: int, service: str, url: str) -> dict:
        if type(sid) is not int or type(revision) is not int:
            raise CatalogError("changed")
        srv = self.world.mcp.get_server(sid)
        entry = self.world.store.query_one("SELECT service FROM mcp_access WHERE server_id=?", (sid,))
        if (not srv or srv["url"] != url or srv["transport"] != "http" or srv["allow_private"]
                or srv["env_keys"] or srv["headers"] or (srv.get("access_revision") or 0) != revision
                or (entry and entry["service"] != service) or (not entry and service != "custom")):
            raise CatalogError("changed")
        return srv

    def _check(self, spec: dict) -> None:
        if "_replace" in spec:
            current = self._replacement(*spec["_replace"])
            if any(current[k] != spec[k] for k in ("name", "allowed_beings", "social")):
                raise CatalogError("changed")
            return
        store = self.world.store
        if not store.query_one("SELECT id FROM beings WHERE id=?", (spec["allowed_beings"][0],)):
            raise CatalogError("resident")
        if store.query_one("SELECT id FROM mcp_servers WHERE lower(name)=lower(?) OR url=?",
                           (spec["name"], spec["url"])):
            raise CatalogError("exists")

    def connect(self, data: dict, origin: str) -> dict:
        service = data.get("service")
        if service == "google-workspace":
            return self._connect_google_batch(data, origin)
        if service == "custom":
            url, method = data.get("url"), data.get("auth")
            if not access.endpoint(url) or method not in ("auto", "public", "bearer", "oauth", "key"):
                raise CatalogError("address")
            name = data.get("name") or urlsplit(url).hostname[:58]
        elif service in PRESETS:
            _, url, method = PRESETS[service]
            name = "mcp-" + service
        else:
            raise CatalogError("invalid")
        try:
            if "replace_id" in data:
                target = (data["replace_id"], data.get("revision"), service, url)
                old = self._replacement(*target)
                spec = self.world.mcp.validate_spec(name=old["name"], transport="http", url=url, resolve_dns=False,
                                                    allowed_beings=old["allowed_beings"], social=old["social"])
                spec["_replace"] = target
            else:
                spec = self.world.mcp.validate_spec(name=name, transport="http", url=url, resolve_dns=False,
                                                    allowed_beings=[data["being"]])
                if not spec["allowed_beings"]:
                    raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise CatalogError("address") from None
        self._check(spec)
        if method in ("oauth", "google"):
            hints = None
            if "_replace" in spec and service == "custom":
                hints = dict(self.world.mcp.login_hints(old))
                if not hints.get("scope"):
                    try:
                        hints["scope"] = access.previous_options(self.world.store, old).get("scope", "")
                    except Exception:
                        raise CatalogError("storage") from None
            return self.authorize(service, method, spec, data, origin, hints=hints)
        auth = {}
        if method in ("bearer", "key"):
            try:
                auth["token"] = access.token(data.get("token"))
            except ValueError:
                raise CatalogError("key") from None
            if method == "key":
                header = {"context7": "CONTEXT7_API_KEY", "developer-knowledge": "X-Goog-Api-Key"}.get(service, data.get("header", ""))
                if header == "" and "_replace" in spec and service == "custom":
                    try:
                        header = access.previous_options(self.world.store, old).get("header", "")
                    except Exception:
                        raise CatalogError("storage") from None
                if not isinstance(header, str) or len(header) > 80 or not KEY_HEADER.fullmatch(header):
                    raise CatalogError("header")
                auth["header"] = header
            if service == "github-tools":
                auth["github_readonly"] = True
        try:
            tools = self.probe(spec, auth)
        except CatalogError as exc:
            if method == "auto" and str(exc) == "login":
                return self.authorize(service, "oauth", spec, data, origin, hints=exc.hints)
            raise
        return self.install(service, spec, auth, tools)

    def _connect_google_batch(self, data: dict, origin: str) -> dict:
        if "replace_id" in data:
            raise CatalogError("invalid")
        raw = data.get("services")
        if not isinstance(raw, list):
            raise CatalogError("services")
        selected: list[str] = []
        for item in raw:
            if not isinstance(item, str) or item not in PRESETS or PRESETS[item][2] != "google":
                raise CatalogError("invalid")
            if item not in selected:
                selected.append(item)
        if not selected:
            raise CatalogError("services")
        specs: list[tuple[str, dict]] = []
        try:
            for svc_id in selected:
                _, url, _ = PRESETS[svc_id]
                spec = self.world.mcp.validate_spec(name="mcp-" + svc_id, transport="http", url=url,
                                                    resolve_dns=False, allowed_beings=[data["being"]])
                if not spec["allowed_beings"]:
                    raise ValueError()
                specs.append((svc_id, spec))
        except (ValueError, KeyError, TypeError):
            raise CatalogError("address") from None
        for _, spec in specs:
            self._check(spec)
        return self.authorize("google-workspace", "google", specs[0][1], data, origin, batch=specs)

    def probe(self, spec: dict, auth: dict) -> list:
        try:
            if auth.get("client", {}).get("token_endpoint") == "https://oauth2.googleapis.com/token":
                spec = {**spec, "access_service": "google-workspace"}
            return self.world.mcp.probe(spec, auth)
        except Exception as exc:
            cause = exc.__cause__ or exc
            if not auth and isinstance(cause, urllib.error.HTTPError) and cause.code == 401:
                question = CatalogError("login")
                question.hints = access.challenge(cause)
                raise question from None
            raise CatalogError("probe") from None

    def install(self, service: str, spec: dict, auth: dict, tools: list) -> dict:
        if not tools:
            raise CatalogError("empty")
        with self.world.store.tx():
            self._check(spec)
            if "_replace" in spec:
                server = self._replacement(*spec["_replace"])
                self.world.mcp.release_access(server["id"])
            else:
                server = self.world.mcp.add_server(**spec, resolve_dns=False)
            try:
                access.save(self.world.store, server, service, auth)
            except Exception:
                raise CatalogError("storage") from None
            server = self.world.mcp.get_server(server["id"])
            self.world.mcp._note(server, tools, "")
            return {"id": server["id"], "count": len(tools), **self.overview()}

    def install_batch(self, items: list[tuple[str, dict, list]], auth: dict) -> dict:
        if not items:
            raise CatalogError("empty")
        installed: list[dict] = []
        grant_owner = None
        total = 0
        with self.world.store.tx():
            for service, spec, tools in items:
                if not tools:
                    raise CatalogError("empty")
                self._check(spec)
                server = self.world.mcp.add_server(**spec, resolve_dns=False)
                try:
                    if len(items) > 1 and grant_owner is None:
                        grant_owner = server["id"]
                    access.save(self.world.store, server, service, auth, grant_owner=grant_owner)
                except Exception:
                    raise CatalogError("storage") from None
                server = self.world.mcp.get_server(server["id"])
                self.world.mcp._note(server, tools, "")
                installed.append({"id": server["id"], "service": service, "count": len(tools)})
                total += len(tools)
            return {"id": installed[0]["id"], "ids": [row["id"] for row in installed],
                    "installed": installed, "failed": [], "count": total, **self.overview()}

    def authorize(self, service: str, method: str, spec: dict, data: dict, origin: str, *,
                  hints: dict | None = None, batch: list[tuple[str, dict]] | None = None) -> dict:
        google = method == "google"
        route = "google" if google else service
        redirect = _redirect(origin, route)
        verifier = secrets.token_urlsafe(48)
        state, ticket = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        params = {"response_type": "code", "redirect_uri": redirect, "state": state,
                  "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("="),
                  "code_challenge_method": "S256"}
        if google:
            try:
                if data.get("client_id") or data.get("client_secret"):
                    client = {k: access.token(data[k]) for k in ("client_id", "client_secret")}
                else:
                    client = access.google_client(self.world.store, data.get("replace_id"))
                if not client:
                    raise ValueError()
            except (KeyError, ValueError):
                raise CatalogError("google") from None
            client["token_endpoint"] = "https://oauth2.googleapis.com/token"
            authorize = "https://accounts.google.com/o/oauth2/v2/auth"
            issuer, required = "https://accounts.google.com", False
            target_services = [svc_id for svc_id, _ in batch] if batch else [service]
            scopes: list[str] = []
            for svc_id in target_services:
                for name in GOOGLE[svc_id.removeprefix("google-")][2].split():
                    if name not in scopes:
                        scopes.append(name)
            params.update(access_type="offline", prompt="consent",
                          scope=" ".join("https://www.googleapis.com/auth/" + s for s in scopes))
        else:
            try:
                authorize, client, issuer, required = mcp_oauth.register(
                    spec["url"], redirect, (hints or {}) if service == "custom" else None)
            except Exception:
                raise CatalogError("registration") from None
            params["resource"] = spec["url"]
            if service in ("linear", "neon"):
                params["scope"] = "read"
        if client.get("scope"):
            params["scope"] = client["scope"]
        if params.get("scope"):
            client.update(scope=params["scope"], read_only=google or service in ("linear", "neon"))
        params["client_id"] = client["client_id"]
        with self.lock:
            self._expire()
            if len(self.pending) >= 32:
                raise CatalogError("busy")
            self.pending[ticket] = dict(state=state, verifier=verifier, redirect=redirect, origin=origin, route=route,
                                        issuer=issuer, required=required, client=client, spec=spec, service=service,
                                        batch=batch, until=time.monotonic() + 600)
        return {"authorize": authorize + "?" + urlencode(params), "ticket": ticket}

    def _expire(self):
        now = time.monotonic()
        self.completed = {t: v for t, v in self.completed.items() if v[0] > now}
        for ticket in list(self.pending):
            if self.pending[ticket]["until"] <= time.monotonic():
                del self.pending[ticket]

    def callback(self, route: str, query: dict) -> bool:
        """A callback only stages the code. Completion requires the original browser's private ticket."""
        if any(len(query[k]) != 1 for k in ("state", "code", "iss", "error") if k in query):
            return False
        state = query.get("state", [""])[0]
        if not state or not state.isascii():
            return False
        with self.lock:
            self._expire()
            for item in self.pending.values():
                if item["route"] != route or not secrets.compare_digest(item["state"], state) or "code" in item:
                    continue
                issuer = query.get("iss", [None])[0]
                if (item["required"] or issuer is not None) and issuer != item["issuer"]:
                    return False
                code = query.get("code", [""])[0]
                item["code"] = code if "error" not in query and 0 < len(code) <= 8192 else ""
                return bool(item["code"])
        return False

    def finish(self, ticket: str, cancel: bool, origin: str, *, resume: bool = False) -> dict:
        with self.lock:
            self._expire()
            if resume and not cancel and ticket in self.completed:
                _, owner, kind, payload = self.completed[ticket]
                if owner != origin:
                    raise CatalogError("expired")
                if kind == "retry":
                    return payload
                state = self.overview()
                if kind == "batch":
                    records, failed, total = payload
                    if not all(any(row["id"] == rec["id"] and row["revision"] == rec["revision"]
                                   for row in state["connected"]) for rec in records):
                        raise CatalogError("changed")
                    installed = [{"id": rec["id"], "service": rec["service"], "count": rec["count"]} for rec in records]
                    return {"id": installed[0]["id"], "ids": [rec["id"] for rec in installed],
                            "installed": installed, "failed": list(failed), "count": total, **state}
                sid, revision, count = payload
                if not any(row["id"] == sid and row["revision"] == revision for row in state["connected"]):
                    raise CatalogError("changed")
                return {"id": sid, "count": count, **state}
            item = self.pending.get(ticket)
            if not item or item["origin"] != origin:
                raise CatalogError("expired")
            if cancel:
                if item.get("committing"):
                    raise CatalogError("busy")
                del self.pending[ticket]
                return {"cancelled": True}
            if "code" not in item or item.get("finishing"):
                return {"pending": True}
            item["finishing"] = True
        try:
            if not item["code"]:
                raise CatalogError("denied")
            batch = item.get("batch")
            if batch:
                for _, spec in batch:
                    self._check(spec)
            else:
                self._check(item["spec"])
            try:
                auth = access.exchange(item["client"], grant_type="authorization_code", code=item["code"],
                                       code_verifier=item["verifier"], redirect_uri=item["redirect"])
            except access.GrantError:
                raise CatalogError("permissions") from None
            except Exception:
                raise CatalogError("exchange") from None
            if batch:
                ready: list[tuple[str, dict, list]] = []
                failed: list[str] = []
                saw_probe_error = False
                for svc_id, spec in batch:
                    with self.lock:
                        self._expire()
                        if ticket not in self.pending:
                            raise CatalogError("expired")
                    try:
                        tools = self.probe(spec, auth)
                    except CatalogError:
                        saw_probe_error = True
                        failed.append(svc_id)
                        continue
                    if tools:
                        ready.append((svc_id, spec, tools))
                    else:
                        failed.append(svc_id)
                if not ready:
                    raise CatalogError("probe" if saw_probe_error else "empty")
                # Back or Cancel may have been pressed while the provider was responding.
                with self.lock:
                    self._expire()
                    if not self.pending.get(ticket):
                        raise CatalogError("expired")
                    if failed:
                        # Only a new Google consent can narrow a grant. Keep no tokens for this attempt.
                        retry = {"retry": [service for service, _, _ in ready], "failed": failed}
                        if len(self.completed) >= 128:
                            self.completed.pop(next(iter(self.completed)))
                        self.completed[ticket] = (time.monotonic() + 180, origin, "retry", retry)
                        return retry
                    item["committing"] = True
                response = self.install_batch(ready, auth)
                revisions = {row["id"]: row["revision"] for row in response["connected"]}
                records = [{**rec, "revision": revisions[rec["id"]]} for rec in response["installed"]]
                with self.lock:
                    if len(self.completed) >= 128:
                        self.completed.pop(next(iter(self.completed)))
                    self.completed[ticket] = (time.monotonic() + 180, origin, "batch",
                                              (records, list(failed), response["count"]))
                return response
            tools = self.probe(item["spec"], auth)
            # Back or Cancel may have been pressed while the provider was responding.
            with self.lock:
                self._expire()
                if not self.pending.get(ticket):
                    raise CatalogError("expired")
                item["committing"] = True
            response = self.install(item["service"], item["spec"], auth, tools)
            sid = response["id"]
            revision = next(row["revision"] for row in response["connected"] if row["id"] == sid)
            with self.lock:
                if len(self.completed) >= 128:
                    self.completed.pop(next(iter(self.completed)))
                self.completed[ticket] = (time.monotonic() + 180, origin, "single", (sid, revision, len(tools)))
            return response
        finally:
            with self.lock:
                self.pending.pop(ticket, None)
