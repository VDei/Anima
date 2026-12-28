"""Google Workspace stateless requests and one-use, creator-approved continuations."""

from __future__ import annotations

import json
import secrets
import time

from .. import credentials
from ..store import Store

VERSION = "2026-07-28"


def request(headers: dict, method: str, params: dict) -> dict:
    headers.update({"MCP-Protocol-Version": VERSION, "Mcp-Method": method})
    if method == "tools/call":
        headers["Mcp-Name"] = params["name"]
    return {**params, "_meta": {
        "io.modelcontextprotocol/protocolVersion": VERSION,
        "io.modelcontextprotocol/clientInfo": {"name": "Anima", "version": "1.0"},
        "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
    }}


def clear(store: Store, sid: int) -> None:
    with store.tx() as c:
        c.execute("UPDATE pending_approvals SET status='expired' WHERE status IN ('pending','approved') "
                  "AND id IN (SELECT approval_id FROM mcp_confirmations WHERE server_id=?)", (sid,))
        c.execute("DELETE FROM mcp_confirmations WHERE server_id=?", (sid,))


def _binding(srv: dict, resident: str, params: dict) -> str:
    return json.dumps([srv["id"], srv["access_revision"], resident, params["name"], params["arguments"]],
                      sort_keys=True, separators=(",", ":"), allow_nan=False)


def expire(store: Store) -> None:
    now = time.time()
    if not store.query_one("SELECT 1 FROM mcp_confirmations WHERE expires_at<=? LIMIT 1", (now,)):
        return
    with store.tx() as c:
        c.execute("UPDATE pending_approvals SET status='expired' WHERE status IN ('pending','approved') "
                  "AND id IN (SELECT approval_id FROM mcp_confirmations WHERE expires_at<=?)", (now,))
        c.execute("DELETE FROM mcp_confirmations WHERE expires_at<=?", (now,))


def _open(row) -> dict:
    data = json.loads(credentials._cipher(create=False).decrypt(row["sealed"]))
    if data["id"] != row["id"] or data["until"] <= time.time():
        raise ValueError("This confirmation is no longer available.")
    return data


def approved_request(store: Store, aid: int, resident: str) -> tuple:
    """A later waking may know only the approval number. Keep the arguments on the host."""
    expire(store)
    row = store.query_one(
        "SELECT a.id, g.sealed FROM pending_approvals a JOIN mcp_confirmations g ON g.approval_id=a.id "
        "WHERE a.id=? AND a.being_id=? AND a.action_type='google_mcp' AND a.status='approved'", (aid, resident))
    if not row:
        raise ValueError("Approval not available.")
    sid, revision, owner, name, arguments = json.loads(_open(row)["binding"])
    if owner != resident:
        raise ValueError("Approval not available.")
    return sid, revision, name, arguments


def resume(store: Store, srv: dict, resident: str, params: dict, aid: int | None = None) -> tuple[dict, str]:
    """Locate a matching decision. Defer consumption until transport and credentials are ready."""
    expire(store)
    binding = _binding(srv, resident, params)
    with store.tx() as c:
        rows = c.execute(
            "SELECT a.id, a.status, g.sealed FROM pending_approvals a JOIN mcp_confirmations g "
            "ON g.approval_id=a.id WHERE g.server_id=? AND a.being_id=? AND a.action_type='google_mcp' "
            "AND (? IS NULL OR a.id=?) ORDER BY a.id DESC", (srv["id"], resident, aid, aid)).fetchall()
        for row in rows:
            data = _open(row)
            if data["binding"] != binding:
                continue
            if row["status"] == "pending":
                return params, f"Waiting for creator approval #{row['id']}. Do not repeat this call yet."
            if row["status"] != "approved":
                c.execute("DELETE FROM mcp_confirmations WHERE approval_id=?", (row["id"],))
                return params, "The creator declined this Google request. Do not retry."
            return {**params, "_confirmation": (row["id"], resident)}, ""
    if aid is not None:
        return params, "This confirmation is no longer available."
    return params, ""


def claim(manager, srv: dict, params: dict) -> dict:
    """Claim once before dispatch. Never replay a request with an uncertain outcome."""
    params = dict(params)
    aid, resident = params.pop("_confirmation")
    with manager.store.tx() as c:
        current = manager.get_server(srv["id"], being_id=resident)
        if (not current or not current["enabled"] or current["social"]
                or current.get("access_revision") != srv["access_revision"]):
            raise ValueError("Connection changed.")
        row = c.execute("SELECT a.id, g.sealed FROM pending_approvals a JOIN mcp_confirmations g "
                        "ON g.approval_id=a.id WHERE a.id=? AND g.server_id=? AND a.being_id=? "
                        "AND a.action_type='google_mcp' AND a.status='approved'", (aid, srv["id"], resident)).fetchone()
        if not row or (data := _open(row))["binding"] != _binding(srv, resident, params):
            raise ValueError("Confirmation no longer available.")
        c.execute("DELETE FROM mcp_confirmations WHERE approval_id=?", (aid,))
    return {**params, "requestState": data["state"], "inputResponses": {
        "approval_choice": {"action": "accept", "content": {"approval_choice": "ALLOW_ONCE"}}}}


def ask(queue, srv: dict, resident: str, params: dict, result: dict, redact) -> str:
    """The provider's opaque challenge is never put into the approval, model output or logs."""
    requests = result.get("inputRequests", {})
    state = result.get("requestState")
    prompt = requests.get("approval_choice", {})
    form = prompt.get("params", {})
    field = form.get("requestedSchema", {}).get("properties", {}).get("approval_choice", {})
    if (set(requests) != {"approval_choice"} or prompt.get("method") != "elicitation/create"
            or form.get("mode") != "form" or "ALLOW_ONCE" not in field.get("enum", [])
            or not isinstance(state, str) or not state or len(state) > 65536 or not form.get("message")):
        raise ValueError("Unsupported Google confirmation.")
    message = redact(str(form["message"]).replace(state, "[private]"))
    if len(message) > 10000:
        raise ValueError("Confirmation too long.")
    with queue.store.tx() as c:
        current = queue.world.mcp.get_server(srv["id"], being_id=resident)
        if (not current or not current["enabled"] or current["social"]
                or current.get("access_revision") != srv["access_revision"]):
            raise ValueError("Connection changed.")
        aid = queue.create(being_id=resident, action_type="google_mcp",
                           summary=f"Google · Allow once · {srv['name']}.{params['name']}",
                           payload={"question": message, "request": secrets.token_hex(8)})["id"]
        data = {"id": aid, "binding": _binding(srv, resident, params), "state": state,
                "until": time.time() + 7 * 86400}
        sealed = credentials._cipher(create=False).encrypt(json.dumps(data).encode())
        c.execute("INSERT INTO mcp_confirmations(approval_id,server_id,sealed,expires_at) VALUES(?,?,?,?)",
                  (aid, srv["id"], sealed, data["until"]))
    return f"Google requires creator approval #{aid}. Once approved, use mcp(action='resume', approval_id={aid})."
