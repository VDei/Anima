"""Proactive Life Partner Engine: morning briefings, diary-based life check-ins, and Human-in-the-Loop approvals."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import shlex
import smtplib
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses, parseaddr
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..config import read_clock
from ..store import Store, parse_row_id, utc_now
from ..tools.connectors import (
    COMMAND_ONLY, HOLDS_THE_HOME, ROOM_NEEDS_SERVER_MODE, TEXT_ONLY_COMMAND, calendar_address, holds_the_home, names_a_room, needs_a_shell,
)
from ..tools import google_mcp
from ..tools.mcp_client import no_value
from ..tools.web import _is_public_url, on_the_wire
from .charter import _wake_time

if TYPE_CHECKING:
    from ..core.world import World

log = logging.getLogger("anima.proactive")


HOME_ACTIONS = ("register_mcp", "add_connector")  # approved, they are carried out by the home and not by the resident
# Behind one of these signs a line is shown from right to left, and he would read another command than the one that is started.
_TURNS_RE = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_SMTP_CLAIM = "Approved. Delivery unconfirmed. Verify the sent mailbox before retrying."


class ApprovalQueue:
    """Universal Human-in-the-Loop approval queue for sensitive external actions."""

    def __init__(self, world: "World") -> None:
        self.world = world
        self.store: Store = world.store

    @staticmethod
    def format_payload_preview(item: dict[str, Any], *, max_body: int | None = None) -> str:
        """Render the full stored action by default. Short alerts can link to /approval ID."""
        atype = str(item.get("action_type") or "").strip()
        payload = item.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        if not isinstance(payload, dict) or not payload:
            return ""
        if atype == "send_email":
            to_v = str(payload.get("to") or "").replace("\r", "").replace("\n", " ").strip()
            subj_v = str(payload.get("subject") or "").replace("\r", "").replace("\n", " ").strip()
            body_v = str(payload.get("body") or "").strip()
            if max_body is not None and len(body_v) > max_body:
                body_v = body_v[:max_body].rstrip() + "…"
            sender = payload.get("from") or "(unverified)"
            if not to_v.isascii() and (plain := on_the_wire(parseaddr(to_v)[1])) and plain not in to_v:  # support@apple.com with a Cyrillic letter in it
                to_v += f" (its server is {plain.rpartition('@')[2]}, a name that can look like another one)"
            return f"From: {sender}\nTo: {to_v}\nSubject: {subj_v}\nBody: {body_v}"
        # He reads it while he decides. In the notice that she gets afterwards it would only be a hint.
        holds = f"\n{HOLDS_THE_HOME}" if payload.get("holds_home") and item.get("status") == "pending" else ""
        if atype == "register_mcp":
            name = str(payload.get("name") or "")
            trans = str(payload.get("transport") or "stdio")
            command = [str(payload.get("command") or ""), *map(str, payload.get("args") or [])]
            # Quoted, an argument with spaces or line breaks cannot pass for something else.
            target = (" ".join(part if re.fullmatch(r"[\w@%+=:,./~-]+", part) else json.dumps(part, ensure_ascii=False) for part in command)
                      if trans == "stdio" else str(payload.get("url") or ""))
            envs = ", ".join(payload.get("env_keys") or []) or "(none)"
            priv = " | allow_private=true" if payload.get("allow_private") else ""
            priv += " | social visit (clean bag)" if payload.get("social") else ""
            priv += " | replaces the existing server of this name" if payload.get("replaces") else ""
            allowed = payload.get("allowed_beings") if isinstance(payload.get("allowed_beings"), list) else []
            scope = f"only {', '.join(allowed)}" if allowed else "all residents"
            hdrs = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
            hdr_line = f"\nHeaders: {', '.join(f'{k}<-${v}' for k, v in hdrs.items())}" if hdrs else ""
            note = "" if trans == "http" else f"\n{COMMAND_ONLY}"
            return f"MCP Server for {scope}: {name} ({trans}{priv})\nTarget: {target}{holds}\nEnv keys: {envs}{hdr_line}{note}"
        if atype == "google_mcp":
            question = str(payload.get("question", ""))
            return question if max_body is None else question[:max_body]
        if atype == "add_connector":
            kind = str(payload.get("kind") or "")
            val = str(payload.get("value") or "")
            return (f"Connector ({kind}): {val}{holds}" + (f"\nReplaces: {payload['replaces']}" if payload.get("replaces") else "")
                    + (f"\n{COMMAND_ONLY}" if kind == "calendar_cli_cmd" else ""))
        raw_j = json.dumps(payload, ensure_ascii=False)
        if max_body is not None and len(raw_j) > max_body:
            raw_j = raw_j[:max_body].rstrip() + "…"
        return f"Payload: {raw_j}"

    def create(
        self,
        *,
        being_id: str,
        action_type: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        episode_id: int | None = None,
    ) -> dict[str, Any]:
        atype = str(action_type or "external_action").strip()[:40]
        summ = _TURNS_RE.sub("", " ".join(str(summary or "").split()))  # on one line it cannot imitate the preview below it
        if not summ:
            raise ValueError("Approval summary is required.")
        if len(summ) > 500:
            raise ValueError(f"The explanation has {len(summ)} characters, and there is room for 500, so nothing was asked for. Make it shorter. "
                             "`request_approval` can take details in its payload.")
        clean_payload = dict(payload or {})
        if atype == "send_email":
            to = clean_payload.get("to")
            to_addr = str((to[0] if isinstance(to, list) and len(to) == 1 else to) or "").strip()
            subj = str(clean_payload.get("subject") or "").replace("\r", "").replace("\n", " ").strip()
            body = str(clean_payload.get("body") or "").strip()
            if not to_addr or "@" not in to_addr or "\r" in to_addr or "\n" in to_addr:
                raise ValueError("send_email approval requires a valid payload.to email address.")
            people = [address for _, address in getaddresses([to_addr])]
            if len(people) != 1 or people[0].count("@") != 1 or not all(people[0].split("@")):
                raise ValueError("payload.to must be one email address. For several people make several requests.")
            if more := sorted(str(key) for key, value in clean_payload.items() if value and key not in ("to", "subject", "body", "from")):
                raise ValueError(f"A letter goes to one person as plain text. This request cannot do: {', '.join(more)}.")
            if not subj:
                raise ValueError("send_email approval requires a non-empty payload.subject.")
            if not body:
                raise ValueError("send_email approval requires a non-empty payload.body.")
            if len(to_addr) > 200 or len(subj) > 200 or len(body) > 10_000:
                raise ValueError("Email exceeds the recipient, subject or body limit (200/200/10000 characters).")
            clean_payload = {"to": to_addr, "subject": subj, "body": body, **self.world.email_channel.smtp_identity()}
        elif atype == "register_mcp":
            clean_payload = self.world.mcp.validate_spec(
                name=str(clean_payload.get("name") or ""),
                transport=str(clean_payload.get("transport") or "stdio"),
                command=str(clean_payload.get("command") or ""),
                args=clean_payload.get("args"),
                url=str(clean_payload.get("url") or ""),
                env_keys=clean_payload.get("env_keys"),
                headers=clean_payload.get("headers") if isinstance(clean_payload.get("headers"), dict) else None,
                allow_private=bool(clean_payload.get("allow_private", False)),
                social=bool(clean_payload.get("social", False)),
                allowed_beings=clean_payload.get("allowed_beings"),
            )
            self._look_through(clean_payload, [clean_payload["command"], *clean_payload["args"]])
        elif atype == "add_connector":
            kind = str(clean_payload.get("kind") or "").strip().lower()
            val = str(clean_payload.get("value") or "").strip()
            if kind not in ("calendar_ics_url", "calendar_ics_path", "calendar_cli_cmd"):
                raise ValueError("add_connector kind must be calendar_ics_url, calendar_ics_path, or calendar_cli_cmd.")
            if not val or any(ch in val for ch in ("\r", "\n", "\x00")):
                raise ValueError("add_connector requires a valid non-empty value.")
            if kind == "calendar_ics_url" and not calendar_address(val).startswith(("http://", "https://")):
                raise ValueError("calendar_ics_url must start with https://, http:// or webcal://.")
            if len(val) > 1000:
                raise ValueError("add_connector value is too long (at most 1000 characters).")
            if kind == "calendar_ics_path" and not Path(val).expanduser().is_absolute():
                raise ValueError(f"There is no file '{val}' in your room. Name a file of your room, or the whole path of another one.")
            if kind == "calendar_ics_url" and not (public := _is_public_url(calendar_address(val), resolve_dns=False, check_query_secrets=False))[0]:
                raise ValueError(f"The home cannot read this calendar: {public[1]}")
            clean_payload = {"kind": kind, "value": val}
            if kind == "calendar_cli_cmd":
                if refusal := needs_a_shell(val):
                    raise ValueError(refusal)
                self._look_through(clean_payload, shlex.split(val))
        # In the text of a letter they can be right, as in Hebrew, and its reader sees the same as he does.
        if _TURNS_RE.search(clean_payload["to"] if atype == "send_email" else json.dumps(clean_payload, ensure_ascii=False)):
            raise ValueError("The request holds a sign that turns the reading direction, so your creator could not see what it really says. Write it without.")
        now = utc_now()
        with self.store.tx() as c:
            same = c.execute("SELECT id FROM pending_approvals WHERE being_id=? AND action_type=? AND summary=? AND payload=? AND status='pending'",
                             (being_id, atype, summ, json.dumps(clean_payload, ensure_ascii=False))).fetchone()
            if same:  # she has asked for the very same already, and he need not decide it twice
                return self.get(same["id"])
            cur = c.execute(
                "INSERT INTO pending_approvals(being_id, episode_id, action_type, summary, payload, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                (being_id, episode_id, atype, summ, json.dumps(clean_payload, ensure_ascii=False), now),
            )
            aid = int(cur.lastrowid)
        self._name_replaced(atype, clean_payload)
        item = {
            "id": aid,
            "being_id": being_id,
            "episode_id": episode_id,
            "action_type": atype,
            "summary": summ,
            "payload": clean_payload,
            "status": "pending",
            "created_at": now,
        }
        self.store.log_event("approval_requested", {"id": aid, "action_type": atype, "summary": summ[:160]}, being_id=being_id)
        self.store.after_commit(lambda: self.world.publish("approval_requested", item))
        return item

    def list(
        self, *, being_id: str | None = None, status: str | None = None,
        limit: int = 25, telegram_after: int | None = None, telegram_destination: str = "",
    ) -> list[dict[str, Any]]:
        google_mcp.expire(self.store)
        clauses: list[str] = []
        params: list[Any] = []
        if being_id:
            clauses.append("being_id = ?")
            params.append(being_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        order = "id DESC"
        if telegram_after is not None:
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM kv WHERE key='tg_approval_notified:' || pending_approvals.id AND value=?)"
            )
            params.append(json.dumps(telegram_destination) if telegram_destination else "true")
            # Rotate past failed deliveries, wrapping to retry them after
            # pending approvals that have not yet had a chance to send.
            order = "(id <= ?), id ASC"
            params.append(telegram_after)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = self.store.query(f"SELECT * FROM pending_approvals {where} ORDER BY {order} LIMIT ?", tuple(params))
        return [self._present(row) for row in rows]

    def recent_deliveries(self, being_id: str, *, limit: int = 15) -> list[dict[str, Any]]:
        # An old request can be the latest decision, regardless of the size
        # of the pending queue. Keep active deliveries visible while it grows.
        rows = self.store.query(
            "WITH mail AS (SELECT id, action_type, status, result, decided_at, position FROM pending_approvals "
            "LEFT JOIN email_delivery_order ON approval_id=id "
            "WHERE being_id=? AND action_type='send_email' AND status IN ('executed','failed','delivery_unknown')) "
            "SELECT id, action_type, status, result, decided_at FROM mail WHERE id IN "
            "(SELECT id FROM mail WHERE result != ? ORDER BY position DESC, decided_at DESC, id DESC LIMIT ?) "
            "OR result=? ORDER BY (result=?) DESC, position DESC, decided_at DESC, id DESC",
            (being_id, _SMTP_CLAIM, limit, _SMTP_CLAIM, _SMTP_CLAIM),
        )
        for row in rows:
            self._delivery_state(row)
        return rows

    def _delivery_state(self, item: dict[str, Any]) -> None:
        # Keep the durable unknown-outcome marker for crash recovery. While
        # the deciding process is alive it is too early to suggest a retry.
        if item["status"] != "delivery_unknown" or item["result"] != _SMTP_CLAIM:
            return
        lock = self.world.approval_lock(item["id"])
        # Multiple readers must not impersonate an active sender. Release
        # the shared probe before reading the result of a possible race.
        acquired = lock.acquire(shared=True)
        if acquired:
            lock.release()
        latest = self.store.query_one(
            "SELECT status,result FROM pending_approvals WHERE id=?", (item["id"],),
        )
        if latest:
            item.update(latest)
        if not acquired and item["status"] == "delivery_unknown" and item["result"] == _SMTP_CLAIM:
            item.update(status="sending", result="Sending email. Wait for the final delivery status.")

    def get(self, approval_id: int, *, being_id: str | None = None) -> dict[str, Any] | None:
        if parse_row_id(approval_id) is None:
            return None
        google_mcp.expire(self.store)
        row = self.store.query_one(
            "SELECT * FROM pending_approvals WHERE id=? AND (? IS NULL OR being_id=?)",
            (int(approval_id), being_id, being_id),
        )
        if not row:
            return None
        return self._present(row)

    def _present(self, row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        self._delivery_state(item)
        try:
            item["payload"] = json.loads(item.get("payload") or "{}")
        except Exception:
            item["payload"] = {}
        if item["status"] == "pending":
            self._name_replaced(item["action_type"], item["payload"])
        return item

    def _name_replaced(self, action: str, payload: dict[str, Any]) -> None:
        """What an approval would replace now. It may have been added after the request."""
        command = self.world.config.calendar_cli_cmd
        if action == "register_mcp" and self.world.mcp.get_server(str(payload.get("name") or "")):
            payload["replaces"] = True
        elif action == "add_connector" and payload.get("kind") == "calendar_cli_cmd" and command not in ("", payload.get("value")):
            payload["replaces"] = command

    def _look_through(self, payload: dict[str, Any], command: list[str]) -> None:
        """Which folders a command names: a room is refused, and of one that holds the home he is told."""
        if not self.world.config.server_mode and names_a_room(self.world.config, command):
            raise ValueError(ROOM_NEEDS_SERVER_MODE)
        if holds_the_home(self.world.config, command):
            payload["holds_home"] = True

    def decide(
        self,
        approval_id: int,
        *,
        approve: bool,
        decided_by: str = "creator",
        note: str = "",
        check_command: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Atomically approve or reject a pending request (prevents double-execution)."""
        if parse_row_id(approval_id) is None:
            return {"ok": False, "error": "Invalid approval ID."}
        lock = self.world.approval_lock(approval_id)
        if not lock.acquire():
            return {"ok": False, "busy": True, "error": f"Approval #{approval_id} is already being decided."}
        try:
            return self._decide_locked(approval_id, approve, decided_by, note, check_command)
        finally:
            lock.release()

    def _decide_locked(
        self, approval_id: int, approve: bool, decided_by: str, note: str,
        check_command: Callable[[], None] | None,
    ) -> dict[str, Any]:
        now = utc_now()
        target_status = "approved" if approve else "rejected"
        with self.store.tx() as c:
            if check_command:
                check_command()
            google_mcp.expire(self.store)
            cur = c.execute(
                "UPDATE pending_approvals SET status = ?, decided_at = ?, decided_by = ? "
                "WHERE id = ? AND status = 'pending'",
                (target_status, now, decided_by, int(approval_id)),
            )
            if cur.rowcount == 0:
                existing = c.execute("SELECT status FROM pending_approvals WHERE id = ?", (int(approval_id),)).fetchone()
                if not existing:
                    return {"ok": False, "error": f"Approval #{approval_id} not found."}
                return {"ok": False, "error": f"Approval #{approval_id} is already '{existing['status']}'."}
            row = c.execute("SELECT * FROM pending_approvals WHERE id = ?", (int(approval_id),)).fetchone()

            # Durable claim before SMTP. If the process dies after the server
            # accepts DATA there is no safe way to infer delivery or resend.
            if approve and row["action_type"] == "send_email":
                c.execute(
                    "UPDATE pending_approvals SET status='delivery_unknown', result=? WHERE id=?",
                    (_SMTP_CLAIM, approval_id),
                )
            else:
                c.execute("UPDATE pending_approvals SET result=? WHERE id=?", (note.strip()[:600], approval_id))
            # A crash during SMTP leaves a durable unknown-outcome notice.
            # The OS lock keeps another process from announcing it prematurely.
            c.execute("INSERT INTO pending_approval_notices VALUES (?)", (approval_id,))

        item = dict(row)
        try:
            payload = json.loads(item.get("payload") or "{}")
        except Exception:
            payload = {}
        bid = str(item["being_id"])
        final_status = target_status
        result_text = note.strip()

        if approve and item["action_type"] == "send_email":
            self.world.publish("approval_sending", {"id": int(approval_id), "being_id": bid})
            try:
                res = self.world.email_channel.send_approved_email(
                    to_addr=str(payload.get("to") or ""),
                    subject=str(payload.get("subject") or ""),
                    body=str(payload.get("body") or ""),
                    expected_account=str(payload.get("smtp_account") or ""),
                )
                if not res.get("ok", True):
                    raise RuntimeError(res.get("error") or "SMTP rejected the message")
                final_status = "executed"
                result_text = f"Email sent to {res['to']} ({res['subject']})."
            except (TimeoutError, ConnectionError, smtplib.SMTPServerDisconnected):
                final_status = "delivery_unknown"
                result_text = "Delivery unconfirmed. Verify the sent mailbox before retrying."
            except Exception as exc:
                final_status = "failed"
                result_text = f"Email send failed: {exc}"
            with self.store.tx() as c:
                c.execute(
                    "UPDATE pending_approvals SET status = ?, result = ? WHERE id = ?",
                    (final_status, result_text[:600], int(approval_id)),
                )
                c.execute("INSERT INTO email_delivery_order(approval_id) VALUES (?)", (approval_id,))
        elif approve and item["action_type"] in HOME_ACTIONS:
            final_status, result_text = self._carry_out(approval_id, item["action_type"], payload)

        self.store.log_event(
            "approval_decided",
            {"id": int(approval_id), "status": final_status, "decided_by": decided_by},
            being_id=bid,
        )
        self.world.publish(
            "approval_decided",
            {"id": int(approval_id), "being_id": bid, "status": final_status, "result": result_text},
        )
        self._deliver_notice(approval_id)
        outcome = {"id": int(approval_id), "status": final_status, "result": result_text, "summary": item["summary"]}
        if final_status in ("failed", "delivery_unknown"):
            return {"ok": False, "error": result_text, **outcome}
        return {"ok": True, **outcome}

    def _carry_out(self, approval_id: int, action: str, payload: dict[str, Any], *, connect: bool = True) -> tuple[str, str]:
        """Do what the creator has approved. Doing it a second time changes nothing, so an interrupted one is simply repeated."""
        status = "executed"
        found = dict(payload)
        self._name_replaced(action, found)  # it may have come only after the creator has read the request
        try:
            if action == "register_mcp":
                srv = self.world.mcp.add_server(**{key: payload[key] for key in (
                    "name", "transport", "command", "args", "url", "env_keys", "headers", "allow_private", "social", "allowed_beings") if key in payload},
                    resolve_dns=connect)  # right after a start the network may not be up yet, and every contact checks the address again
                sync = self.world.mcp.sync_tools(srv["id"]) if connect else {}
                if sync.get("ok"):
                    result = f"MCP server '{srv['name']}' connected ({sync['tools_count']} tools discovered)."
                elif connect:  # what the server has said is no part of the creator's decision
                    result = f"MCP server '{srv['name']}' registered, but its tools could not be read yet. The error is in the list of servers."
                else:
                    result = f"MCP server '{srv['name']}' registered after an interruption. Its tools are read when they are first needed."
            else:
                kind, value = str(payload.get("kind") or ""), str(payload.get("value") or "")
                first = False

                def add_source(cfg: Any) -> None:
                    nonlocal first  # if it is repeated after an interruption, this one may be there already
                    first = not {*cfg.calendar_ics_paths, *cfg.calendar_ics_urls, cfg.calendar_cli_cmd} - {"", value}
                    if kind == "calendar_cli_cmd":
                        cfg.calendar_cli_cmd = value
                    elif value not in (known := getattr(cfg, f"{kind}s")):
                        setattr(cfg, f"{kind}s", [*known, value])

                saved = self.world.config.mutate(add_source)
                if not saved["ok"]:
                    raise RuntimeError(saved["error"])
                problem = self._calendar_problem(kind, value) if connect and self.world.config.connectors_enabled else ""
                result = f"Connector added ({kind}: {value[:160]}).{problem}"
                if monitor := self.world.monitors.watch_first_calendar(first=first):
                    result += (" Its meetings and conflicts are watched from now on, see" if connect and not problem and self.world.config.connectors_enabled
                               else " See") + f" the monitor '{monitor}'."
            if connect and found.get("replaces"):  # without its text, which may contain a password
                result += " It replaced " + ("the server that had this name." if action == "register_mcp" else "the calendar command that was set before.")
            if action == "register_mcp":
                result += no_value(srv)
            if not self.world.config.connectors_enabled:
                result += " Connectors are switched off in Settings, so it is not used yet."
        except Exception as exc:
            status, result = "failed", f"{'MCP registration' if action == 'register_mcp' else 'Connector setup'} failed: {exc}"
        with self.store.tx() as c:
            c.execute("UPDATE pending_approvals SET status = ?, result = ? WHERE id = ?", (status, result[:600], int(approval_id)))
        return status, result

    def _calendar_problem(self, kind: str, value: str) -> str:
        """One look at the calendar that he has just approved, while he is still there to correct it. The others may have problems of their own."""
        problems: list[str] = []
        with contextlib.suppress(Exception):  # it is connected all the same
            events = self.world.connectors.fetch_calendar_events(warnings=problems)
            if kind == "calendar_cli_cmd" and any(event.get("only_text") for event in events):
                return f" {TEXT_ONLY_COMMAND}"
            number = getattr(self.world.config, f"{kind}s", [value]).index(value) + 1
            name = {"calendar_ics_path": f"Calendar file #{number} ", "calendar_ics_url": f"Remote calendar #{number} "}.get(kind, "Calendar command")
            return next((f" But it cannot be read now: {one}" for one in problems if one.startswith(name)), "")
        return ""

    def recover_legacy_notices(self) -> None:
        # A previous build left the pre-SMTP claim without a notification.
        # Backfill once. An expired signal must never reappear after pruning.
        with self.store.tx() as c:
            if self.store.kv_get("upgrade:smtp_notices"):
                return
            c.execute(
                "UPDATE pending_approvals SET status='delivery_unknown', result=? "
                "WHERE action_type='send_email' AND status='approved'",
                ("Delivery unconfirmed. Verify the sent mailbox before retrying.",),
            )
            c.execute(
                "INSERT OR IGNORE INTO pending_approval_notices(approval_id) "
                "SELECT a.id FROM pending_approvals a WHERE a.action_type='send_email' AND a.status='delivery_unknown' "
                "AND NOT EXISTS (SELECT 1 FROM life_signals s WHERE s.being_id=a.being_id "
                "AND s.dedup_key='approval_dec:' || a.id)"
            )
            self.store.kv_set("upgrade:smtp_notices", True)

    def deliver_pending_notices(self) -> None:
        unfinished = ("SELECT a.* FROM pending_approvals a JOIN pending_approval_notices n ON n.approval_id=a.id "
                      f"WHERE a.id=? AND a.status='approved' AND a.action_type IN {HOME_ACTIONS}")
        for row in self.store.query("SELECT approval_id FROM pending_approval_notices ORDER BY approval_id"):
            lock = self.world.approval_lock(row["approval_id"])
            # Recovery readers can coexist. The notice transaction itself
            # serializes consumption, while SMTP still needs exclusive access.
            if lock.acquire(shared=not self.store.query_one(unfinished, (row["approval_id"],))):
                try:
                    if item := self.store.query_one(unfinished, (row["approval_id"],)):
                        # The process that was at it has stopped. Do not make the heartbeat wait for a server.
                        self._carry_out(item["id"], item["action_type"], json.loads(item["payload"]), connect=False)
                    self._deliver_notice(row["approval_id"])
                finally:
                    lock.release()

    def _deliver_notice(self, approval_id: int) -> None:
        # Only the notification is retryable. Never invoke SMTP in recovery.
        try:
            with self.store.tx() as c:
                item = c.execute(
                    "SELECT a.* FROM pending_approvals a JOIN pending_approval_notices n ON n.approval_id=a.id "
                    "WHERE a.id=?", (approval_id,),
                ).fetchone()
                if not item:
                    return
                status = item["status"]
                if status == "delivery_unknown" and item["result"] == _SMTP_CLAIM:
                    c.execute("UPDATE pending_approvals SET result=? WHERE id=?",
                              ("Delivery unconfirmed. Verify the sent mailbox before retrying.", approval_id))
                    c.execute("INSERT OR IGNORE INTO email_delivery_order(approval_id) VALUES (?)", (approval_id,))
                notify = status != "rejected"
                action = item["action_type"]
                decision = f"Action type: {action}\nStatus: {status}"
                if action != "send_email":
                    decision += f"\nReview the original request with get_approval(approval_id={approval_id})."
                    if status == "approved":
                        decision += " Approval recorded. Execution remains pending. Stay within the reviewed scope."
                if action == "google_mcp" and status == "approved":
                    decision += f" To finish the original request once, use mcp(action='resume', approval_id={approval_id})."
                # She wakes up without the conversation in which she asked, so tell her what it was. Short enough for
                # several decisions in one waking; get_approval has the rest.
                body = 300 if action == "send_email" else None
                request = f"Your request: {item['summary']}\n{self.format_payload_preview(dict(item), max_body=body)}".strip()
                if len(request) > 700:
                    request = request[:700].rstrip() + "…"
                self.world.monitors.record_signal(
                    being_id=item["being_id"], category="approval_decision",
                    severity="urgent" if notify else "normal",
                    title=f"Creator {status} approval #{approval_id}: {item['summary'][:100]}",
                    summary=f"{decision}\n{item['result']}".strip() + f"\n{request}",
                    detail={"approval_id": approval_id, "status": status, "action_type": item["action_type"]},
                    dedup_key=f"approval_dec:{approval_id}", wake_if_urgent=notify,
                )
                c.execute("DELETE FROM pending_approval_notices WHERE approval_id=?", (approval_id,))
        except Exception:
            log.warning("Approval #%s notification deferred", approval_id, exc_info=True)


def _parse_hhmm(raw: str) -> tuple[int, int]:
    return read_clock(raw or "08:30") or (8, 30)  # Config.load() says if it is no time


class ProactiveLifeEngine:
    """Coordinate morning briefings and warm diary/context-based life check-ins."""

    def __init__(self, world: "World") -> None:
        self.world = world
        self.store: Store = world.store

    def _resolve_local_and_utc(self, now_local: datetime | None) -> tuple[datetime, datetime]:
        tz = self.world.config.get_timezone()
        if now_local is None:
            now_l = datetime.now(tz)
        elif now_local.tzinfo is None:
            now_l = now_local.replace(tzinfo=tz)
        else:
            now_l = now_local
        return now_l, now_l.astimezone(timezone.utc)

    @staticmethod
    def calendar_section(cal: dict[str, Any]) -> str:
        text = str(cal["untrusted_text"] or "")
        if len(text) > 1150:  # a full day without places and guests
            text = str(cal.get("brief_text") or text)
        if len(text) > 1150:
            end = "</untrusted_external_content>"
            text = text[:1100].rstrip() + "\n... (truncated)\n" + end if end in text else text[:1150]
        return "Calendar (next 24h):\n" + text

    def trigger_briefing(
        self,
        being_id: str = "primary",
        *,
        now_local: datetime | None = None,
        wake_now: bool = True,
        manual: bool = False,
        schedule: list[str] | None = None,
        check_command: Callable[[], None] | None = None,
        may_wait: Callable[[], bool] | None = None,
        _attempt: int = 0,
    ) -> dict[str, Any]:
        """Compile a grounded morning briefing bundle (calendar, conflicts, diary threads) and queue a wake.

        If a calendar cannot be read, `may_wait` tells whether to do it later.
        """
        being = self.world.get_being(being_id)
        if not being:
            raise ValueError(f"Unknown being '{being_id}'.")
        bid = str(being["id"])
        schedule = schedule or [self.world.config.morning_briefing_time, self.world.config.user_timezone]
        now_l, now_utc = self._resolve_local_and_utc(now_local)
        today_str = now_l.strftime("%Y-%m-%d")
        tz_lbl = now_l.tzname() or "local"

        if manual:
            task = "Your creator has just asked you for this briefing. Write it with `message_creator`."
        elif bid == "primary":
            task = "This is the daily briefing for your creator. Write it with `message_creator`, short and in your own words."
        else:
            task = "The primary resident writes the daily briefing for your creator. Write to them only if you have something of your own for this day."
        sections: list[str] = [f"Morning Briefing Context ({today_str}, {now_l.strftime('%H:%M')} {tz_lbl}):\n{task}"]

        # 1. Read-only Calendar (today + conflicts + imminent prep) if creator enabled connectors
        cal_events_count = 0
        cal_conflicts_count = 0
        source_ids = self.world.connectors.calendar_source_ids() if self.world.config.connectors_enabled else []
        with_calendar = bool(source_ids)
        stamp = {}
        pause_generation = self.store.kv_get("pause_generation", 0)
        if with_calendar and _attempt >= 2:
            sections.append("Calendar unavailable. Schedule changed during both scans.")
        elif with_calendar:
            try:
                cal = self.world.connectors.format_calendar_summary(
                    hours_ahead=24, hours_behind=0, now_utc=now_utc, stamp=stamp,
                )
                if may_wait and any("unavailable" in warning for warning in cal.get("warnings", ())) and may_wait():
                    return {"ok": True, "being_id": bid, "day": today_str, "signal": {"created": False, "skipped": "calendar_unavailable"}}
                cal_events_count = len(cal["events"])
                cal_conflicts_count = len(cal["conflicts"])
                sections.append(self.calendar_section(cal))
            except Exception as exc:
                sections.append(f"Calendar: unavailable ({exc})")

        # Pending signals are included individually when waking. Freezing
        # their count here would misreport cancellations and late arrivals.
        threads = list((being.get("state") or {}).get("focus_threads") or [])
        if threads:
            sections.append("Active Focus Threads:\n" + "\n".join(f"- {t}" for t in threads[:5]))
        recent_notes = self.store.query(
            "SELECT title, updated_at FROM notes WHERE being_id = ? ORDER BY updated_at DESC LIMIT 4",
            (bid,),
        )
        if recent_notes:
            sections.append(
                "Recent Diary / Notes:\n"
                + "\n".join(f"- {n['title']} (updated {_wake_time(str(n['updated_at']), now_l.tzinfo)[:10]})" for n in recent_notes)
            )

        # Keep a version without connector data so revocation need not
        # cancel the briefing or parse potentially untrusted calendar text.
        no_calendar = "\n\n".join([sections[0], *sections[2:]])[:1900] if with_calendar else ""
        bundle = "\n\n".join(sections)
        if len(bundle) > 1900:
            bundle = bundle[:1880].rstrip() + "\n… (truncated)"

        def still_current() -> bool:
            if not self.world.connectors.calendar_read_current(stamp):
                return False
            if check_command:
                check_command()
            return True

        # A requested briefing delays a check-in but leaves the daily
        # schedule and any rescheduling of an automatic issue intact.
        queued = now_utc.isoformat(timespec="seconds")
        checkpoint = ({f"last_manual_briefing_at:{bid}": queued} if manual else {
            f"last_briefing_day:{bid}": today_str, f"last_briefing_at:{bid}": queued,
        })
        sig = self.world.monitors.record_signal(
            being_id=bid,
            category="briefing",
            still_current=still_current,
            severity="urgent" if wake_now else "normal",
            title=f"Morning Briefing ({today_str})",
            summary=bundle,
            detail={"day": today_str, "calendar_events": cal_events_count, "calendar_conflicts": cal_conflicts_count,
                    "manual": bool(manual), "without_calendar": no_calendar, "calendar_sources": source_ids,
                    "schedule": schedule,
                    "queued_at": queued},
            dedup_key="" if manual else f"briefing:{today_str}",
            cooldown_minutes=0 if manual else 720,
            wake_if_urgent=wake_now,
            checkpoint=checkpoint,
        )
        if stamp and sig.get("created") and not self.world.is_paused() and not self.world.config.calendar_ics_paths:
            self.world.monitors.remember_briefing(sig["id"], pause_generation, stamp)
        if sig.get("skipped") == "configuration_changed" and _attempt < 2:
            return self.trigger_briefing(bid, now_local=now_l, wake_now=wake_now, manual=manual, schedule=schedule,
                                         check_command=check_command, may_wait=may_wait, _attempt=_attempt + 1)
        return {"ok": True, "being_id": bid, "day": today_str, "signal": sig, "calendar_events": cal_events_count, "calendar_conflicts": cal_conflicts_count}

    def _morning_schedule(self, bid: str, now_l: datetime) -> tuple[float, bool]:
        bh, bm = _parse_hhmm(self.world.config.morning_briefing_time)
        target = now_l.replace(hour=bh, minute=bm, second=0, microsecond=0)
        # Old builds wrote last_briefing_day on manual requests too.
        # Only a queued or delivered automatic receipt owns the day.
        pending = not self.store.query_one(
            "SELECT 1 FROM life_signals WHERE being_id=? AND dedup_key=? LIMIT 1",
            (bid, f"briefing:{now_l:%Y-%m-%d}"),
        )
        return (now_l - target).total_seconds() / 60.0, pending

    @staticmethod
    def _briefing_soon(delta_mins: float, pending: bool) -> bool:
        # Tomorrow may be near even if today's briefing was delivered.
        return delta_mins >= 24 * 60 - 240 or (pending and -240 <= delta_mins < 0)

    def upcoming_briefing(self, bid: str, now: datetime) -> bool:
        cfg = self.world.config
        if not (cfg.life_partner_mode and cfg.morning_briefing_enabled):
            return False
        delta, pending = self._morning_schedule(bid, now.astimezone(cfg.get_timezone()))
        # A check-in can reach the wake lock before the heartbeat or
        # while the briefing waits for a calendar retry.
        return self._briefing_soon(delta, pending) or (pending and 0 <= delta <= 150)

    def tick_due(self, *, now_local: datetime | None = None) -> dict[str, Any]:
        """Evaluate scheduled morning briefings and gentle life check-ins for all sleeping beings."""
        if not self.world.config.life_partner_mode:
            return {"briefings": [], "checkins": []}
        now_l, now_utc = self._resolve_local_and_utc(now_local)
        today_str = now_l.strftime("%Y-%m-%d")
        briefings_fired: list[str] = []
        checkins_fired: list[str] = []

        beings = self.store.query("SELECT id, status, state FROM beings WHERE status = 'sleeping'")
        for row in beings:
            bid = str(row["id"])
            if not json.loads(row["state"] or "{}").get("birth_done"):
                continue  # her first waking is her own
            # 1. Morning Briefing
            if self.world.config.morning_briefing_enabled:
                schedule = [self.world.config.morning_briefing_time, self.world.config.user_timezone]
                delta_mins, pending = self._morning_schedule(bid, now_l)
                if self._briefing_soon(delta_mins, pending):
                    continue
                if pending:
                    put_off = self.store.kv_get(f"briefing_put_off:{bid}", {})
                    if put_off.get("briefing") != [today_str, *schedule]:
                        put_off = {}
                    if 0.0 <= delta_mins <= 150.0:
                        waited = (now_utc - datetime.fromisoformat(put_off["until"])).total_seconds() if put_off else 0
                        if -240 <= waited < 0:
                            continue
                        looks = put_off["looks"] if put_off and 0 <= waited < 600 else 0  # the computer may have slept since

                        def may_wait() -> bool:
                            """Two more looks for a calendar that cannot be read, and more of them without a connection. But it comes today."""
                            if delta_mins + 2 ** min(looks, 2) > 150 or (now_l + timedelta(minutes=10)).date() != now_l.date():
                                return False
                            found, answered = (self.world.monitors.connection() if looks >= 2 and delta_mins < 140 else None) or (0, True)
                            return looks < 2 or not answered and (found != 1 or looks < 5)

                        result = self.trigger_briefing(bid, now_local=now_l, wake_now=True, schedule=schedule, may_wait=may_wait)
                        if result["signal"].get("created"):
                            briefings_fired.append(bid)
                        elif result["signal"].get("skipped") == "calendar_unavailable":
                            self.store.kv_set(f"briefing_put_off:{bid}", {
                                "briefing": [today_str, *schedule], "looks": looks + 1,
                                "until": (now_utc + timedelta(minutes=2 ** min(looks, 2))).isoformat()})
                        continue

            # 2. Gentle Diary / Life Context Check-in (strictly respects quiet hours & cooldown)
            if self.world.config.life_checkin_enabled:
                if self.world.habits.is_quiet_hours(bid, now_local=now_l):
                    continue
                if self.world.monitors.briefing_cooldown(bid, now_utc):
                    continue
                min_hours = max(4.0, float(self.world.config.life_checkin_min_hours or 18.0))
                last_msg = self.store.query_one(
                    "SELECT id, created_at FROM messages "
                    "WHERE (sender_type = 'creator' AND recipient_id = ?) OR (sender_id = ? AND recipient_type = 'creator') "
                    "ORDER BY id DESC LIMIT 1",
                    (bid, bid),
                )
                if not last_msg:
                    continue
                try:
                    last_dt = datetime.fromisoformat(str(last_msg["created_at"]).replace("Z", "+00:00"))
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    hours_idle = (now_utc - last_dt).total_seconds() / 3600.0
                except Exception:
                    continue
                if hours_idle < min_hours:
                    continue
                # Only trigger if there is genuine diary / focus_thread context worth checking in on
                try:
                    st = json.loads(row.get("state") or "{}")
                except Exception:
                    st = {}
                threads = list(st.get("focus_threads") or [])
                notes = self.store.query(
                    "SELECT title FROM notes WHERE being_id = ? ORDER BY updated_at DESC LIMIT 3",
                    (bid,),
                )
                if not threads and not notes:
                    continue
                context_bits = []
                if threads:
                    context_bits.append("Focus threads: " + "; ".join(threads[:3]))
                if notes:
                    context_bits.append("Recent diary/notes: " + ", ".join(n["title"] for n in notes))
                sig = self.world.monitors.record_signal(
                    being_id=bid,
                    category="life_checkin",
                    severity="urgent",
                    title=f"Gentle life check-in ({int(hours_idle)}h since last exchange)",
                    summary=(
                        f"It has been ~{int(hours_idle)} hours since your last exchange with your creator. "
                        "Check your diary/notes and decide naturally whether a warm, brief check-in feels helpful.\n"
                        + "\n".join(context_bits)
                    ),
                    detail={"hours_idle": round(hours_idle, 1), "threads": threads[:3], "last_message_id": last_msg["id"],
                            "min_hours": min_hours},
                    dedup_key="life_checkin",
                    cooldown_minutes=int(min_hours * 60),
                    wake_if_urgent=True,
                )
                if sig.get("created"):
                    checkins_fired.append(bid)

        return {"briefings": briefings_fired, "checkins": checkins_fired}
