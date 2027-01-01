"""Direct HTTPS access for the connector catalog. No credentials in server specs."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager

from .. import credentials
from ..store import Store
from . import google_mcp
from .web import _is_public_url, _NoRedirectHandler, _read_bounded, contains_likely_secret, deadline_handlers


@contextmanager
def _refresh_lock(store: Store, sid: int):
    """Serialize token rotation for one connection across the CLI and the running home."""
    path = store.db_path.parent / f".mcp-refresh-{sid}.lock"
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield  # closing the file also releases the lock


def challenge(error: urllib.error.HTTPError) -> dict:
    """Take only the Bearer discovery hints. Never reuse arbitrary response headers."""
    raw = str((error.headers or {}).get("WWW-Authenticate", ""))
    if len(raw) > 4096:
        return {}
    match = re.search(r"(?:^|,)\s*Bearer\s+", raw, re.I)
    hints = {}
    if match:
        for field in urllib.request.parse_http_list(raw[match.end():]):
            name, sep, value = field.partition("=")
            if not sep or " " in name.strip():
                break
            if name.strip().lower() in ("resource_metadata", "scope"):
                hints[name.strip().lower()] = value.strip().strip('"')
    return hints


def endpoint(value: object) -> bool:
    """Only static public endpoints. A catalog URL is displayed and stored verbatim."""
    if not isinstance(value, str) or not re.fullmatch(r"https://[A-Za-z0-9._-]+(?::\d+)?(?:/[\w./~%-]*)?", value, re.ASCII):
        return False
    path = urllib.parse.unquote(urllib.parse.urlsplit(value).path)
    return (len(value) <= 1000 and not contains_likely_secret(path)
            and _is_public_url(value, resolve_dns=False)[0])


def fetch_json(url: str, *, form: dict | None = None, payload: dict | None = None) -> dict:
    if not url.startswith("https://") or not _is_public_url(url, check_query_secrets=False)[0]:
        raise ValueError("Invalid service address.")
    headers = {"Accept": "application/json", "User-Agent": "Anima/1.0"}
    body = None
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if payload is not None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    opener = urllib.request.build_opener(_NoRedirectHandler(), *deadline_handlers(12, public_only=True))
    with opener.open(urllib.request.Request(url, body, headers), timeout=12) as response:
        value = json.loads(_read_bounded(response, 2_000_000, 12))
    if not isinstance(value, dict):
        raise ValueError("Invalid service response.")
    return value


def token(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,16384}", value):
        raise ValueError("Invalid access key.")
    return value


class GrantError(ValueError):
    """The provider did not grant the access the owner selected."""


def exchange(client: dict, **grant: str) -> dict:
    params = {k: client[k] for k in ("client_id", "client_secret", "resource") if k in client}
    reply = fetch_json(client["token_endpoint"], form={**params, **grant})
    if str(reply.get("token_type", "Bearer")).lower() != "bearer" or "error" in reply:
        raise ValueError("Authorization failed.")
    # OAuth permits omitting scope for an unchanged grant. Never infer it from tools/list.
    requested = set(client.get("scope", "").split())
    granted = reply.get("scope", client.get("granted", client.get("scope", "")))
    if not isinstance(granted, str) or not requested.issubset(granted.split()):
        raise GrantError("Incomplete grant.")
    if client.get("read_only") and set(granted.split()) != requested:
        raise GrantError("Unexpected permissions.")
    client = {**client, "granted": granted}
    expiry = time.time() + max(1, int(reply["expires_in"])) if "expires_in" in reply else None
    refresh = reply.get("refresh_token") or grant.get("refresh_token")
    return {"client": client, "token": token(reply["access_token"]), "expires": expiry,
            "refresh": token(refresh) if refresh else ""}


def _seal(srv: dict, access: dict) -> bytes:
    data = {"server": srv["id"], "url": srv["url"], "access": access}
    return credentials._cipher(create=True).encrypt(json.dumps(data).encode())


def _unlock(srv: dict, sealed: bytes) -> dict:
    data = json.loads(credentials._cipher(create=False).decrypt(sealed))
    if data["server"] != srv["id"] or data["url"] != srv["url"]:
        raise ValueError("Connector changed.")
    return data["access"]


def save(store: Store, srv: dict, service: str, access: dict, *, grant_owner: int | None = None) -> None:
    method = ("oauth" if "client" in access else "key" if "header" in access else "bearer" if access else "public")
    shared = None
    if grant_owner is not None:
        # Bind every member to its own destination. Only the first server holds the shared tokens.
        if not service.startswith("google-") or access["client"]["token_endpoint"] != "https://oauth2.googleapis.com/token":
            raise ValueError("Invalid group")
        if grant_owner == srv["id"]:
            shared = _seal(srv, access)
        registration = {k: access["client"][k] for k in ("client_id", "client_secret", "token_endpoint")}
        access = {"client": registration, "grant_owner": grant_owner}
    sealed = _seal(srv, access) if access else None
    with store.tx() as c:
        c.execute("INSERT INTO mcp_access(server_id, service, sealed, method, grant_owner, shared_grant) VALUES(?,?,?,?,?,?) "
                  "ON CONFLICT(server_id) DO UPDATE SET service=excluded.service, sealed=excluded.sealed, "
                  "method=excluded.method, revision=revision+1, needs_login=0, grant_owner=NULL, shared_grant=NULL",
                  (srv["id"], service, sealed, method, grant_owner, shared))


def release_group(store: Store, sid: int) -> list[int]:
    """On removal or replacement, keep the app registration but retire the whole grant."""
    with store.tx() as c:
        row = c.execute("SELECT grant_owner FROM mcp_access WHERE server_id=?", (sid,)).fetchone()
        if not row or row["grant_owner"] is None:
            return []
        members = [r[0] for r in c.execute("SELECT server_id FROM mcp_access WHERE grant_owner=?", (row[0],))]
        c.execute("UPDATE mcp_access SET needs_login=1, revision=revision+1, grant_owner=NULL, shared_grant=NULL "
                  "WHERE grant_owner=? AND server_id!=?", (row[0], sid))
        # The caller overwrites or deletes sid within the same transaction.
        return members


def require_login(store: Store, srv: dict) -> bool:
    if not srv.get("access_revision"):
        return False
    with store.tx() as c:
        return bool(c.execute("UPDATE mcp_access SET needs_login=1 WHERE server_id=? AND revision=? AND generation=?",
                              (srv["id"], srv["access_revision"], srv["access_generation"])).rowcount)


def previous_options(store: Store, srv: dict) -> dict:
    """Reuse the original request options without refreshing the credentials."""
    row = store.query_one("SELECT sealed FROM mcp_access WHERE server_id=? AND revision=?",
                          (srv["id"], srv.get("access_revision")))
    if not row or not row["sealed"]:
        return {}
    access = _unlock(srv, row["sealed"])
    return {"scope": access.get("client", {}).get("scope", ""), "header": access.get("header", "")}


def google_client(store: Store, preferred: int | None = None) -> dict | None:
    """Reuse only the app registration for a new consent request."""
    rows = store.query("SELECT s.id, s.url, a.sealed FROM mcp_access a JOIN mcp_servers s ON a.server_id=s.id "
                       "WHERE a.service LIKE 'google-%' AND (? IS NULL OR s.id=?) ORDER BY s.id DESC",
                       (preferred, preferred))
    for row in rows:
        try:
            client = _unlock(row, row["sealed"])["client"]
            if client.get("token_endpoint") == "https://oauth2.googleapis.com/token":
                return {k: client[k] for k in ("client_id", "client_secret")}
        except Exception:
            continue
    return None


def _read_access(store: Store, srv: dict) -> tuple[dict, dict, dict]:
    row = store.query_one(
        "SELECT a.sealed, a.revision, a.generation, a.service, a.method, a.grant_owner, "
        "g.shared_grant, s.url AS owner_url FROM mcp_access a "
        "LEFT JOIN mcp_access g ON g.server_id=a.grant_owner AND g.grant_owner=g.server_id "
        "LEFT JOIN mcp_servers s ON s.id=g.server_id WHERE a.server_id=?", (srv["id"],))
    if srv.get("access_revision") != (row["revision"] if row else None):
        raise ValueError("Connection changed.")
    if not row or not row["sealed"]:
        return {}, {}, srv
    srv["access_generation"] = row["generation"]
    if not row["method"] and (row["service"].startswith("google-") or row["service"] in ("linear", "neon")):
        raise GrantError("Sign in again to verify permissions.")
    access = _unlock(srv, row["sealed"])
    if row["grant_owner"] != access.get("grant_owner"):
        raise GrantError("Sign in again with the remaining services.")
    if row["grant_owner"] is None:
        return access, row, srv
    owner = {"id": row["grant_owner"], "url": row["owner_url"]}
    if not row["shared_grant"]:
        raise GrantError("Sign in again.")
    return _unlock(owner, row["shared_grant"]), row, owner


def _renew(access: dict) -> dict:
    if not access.get("refresh"):
        raise GrantError("Sign in again.")
    try:
        return exchange(access["client"], grant_type="refresh_token", refresh_token=access["refresh"])
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in (400, 401, 403):
            raise GrantError("Sign in again.") from None
        raise


def _load(store: Store, srv: dict) -> dict:
    access, row, owner = _read_access(store, srv)
    if not access.get("expires") or access["expires"] > time.time() + 45:
        return access
    # Re-read after waiting. All members serialize rotation on the same connection.
    with _refresh_lock(store, owner["id"]):
        access, row, owner = _read_access(store, srv)
        if access.get("expires") and access["expires"] <= time.time() + 45:
            try:
                access = _renew(access)
            except GrantError:
                # A failed renewal affects every member. A service-specific 401 only affects that service.
                if row["grant_owner"] is not None:
                    with store.tx() as c:
                        current = c.execute("SELECT 1 FROM mcp_access WHERE server_id=? AND grant_owner=? "
                                            "AND revision=? AND generation=?", (srv["id"], owner["id"],
                                            row["revision"], row["generation"])).fetchone()
                        if current:
                            members = c.execute("SELECT server_id FROM mcp_access WHERE grant_owner=?", (owner["id"],)).fetchall()
                            for member in members:
                                google_mcp.clear(store, member["server_id"])
                            c.execute("UPDATE mcp_access SET needs_login=1, revision=revision+1, "
                                      "grant_owner=NULL, shared_grant=NULL WHERE grant_owner=?", (owner["id"],))
                raise
            sealed = _seal(owner, access)
            with store.tx() as c:
                if row["grant_owner"] is not None:
                    if not c.execute("UPDATE mcp_access SET shared_grant=? WHERE server_id=? AND shared_grant=?",
                                     (sealed, owner["id"], row["shared_grant"])).rowcount:
                        raise ValueError("Connection changed.")
                    c.execute("UPDATE mcp_access SET generation=generation+1 WHERE grant_owner=?", (owner["id"],))
                elif not c.execute("UPDATE mcp_access SET sealed=?,generation=generation+1 WHERE server_id=? AND sealed=?",
                                   (sealed, srv["id"], row["sealed"])).rowcount:
                    raise ValueError("Connection changed.")
            srv["access_generation"] += 1
        return access


def headers_for(store: Store, srv: dict) -> tuple[dict, list[str]]:
    try:
        access = _load(store, srv) if srv.get("id") else srv.get("_probe", {})
        if not access:
            return {}, []
        if not endpoint(srv["url"]) or srv.get("allow_private"):
            raise ValueError("Invalid destination.")
        key = token(access["token"])
        header = access.get("header", "Authorization")
        headers = {header: "Bearer " + key if header == "Authorization" else key}
        if access.get("github_readonly"):
            headers["X-MCP-Readonly"] = "true"
        return headers, [key]
    except GrantError:
        require_login(store, srv)
        raise RuntimeError("Cannot renew access with the requested permissions. Reconnect in Settings.") from None
    except Exception:
        raise RuntimeError("Cannot unlock or renew this connection. Reconnect in Settings.") from None
