"""Cross-instance Anima Federation over private Tailscale / local HTTP (e.g. Mica <-> Tess).

Security & anti-loop guarantees:
- Disabled unless `federation_enabled = True`
- Constant-time Bearer token authentication + HMAC-SHA256 body signature + ±300s timestamp replay guard
- Outbound HTTP blocks redirects (`_NoRedirectHandler`) so federation tokens can never leak
- Per-peer hourly rate limit and minimum cooldown prevent runaway agent-to-agent ping-pong loops
- Incoming peer messages are clearly framed as `<untrusted_peer_message>` (never creator authority)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from ..store import Store, utc_now

if TYPE_CHECKING:
    from ..core.world import World

log = logging.getLogger("anima.federation")

_REPLAY_WINDOW_SECS = 300


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Blocked redirect ({code}) on federation request", headers, fp)


def _sign_body(token: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(token.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


class FederationHub:
    """Manage remote Anima peers and authenticated cross-instance messaging."""

    def __init__(self, world: "World") -> None:
        self.world = world
        self.store: Store = world.store

    def instance_name(self) -> str:
        name = str(self.world.config.federation_instance_name or "").strip()
        if name:
            return name
        primary = self.world.get_being("primary")
        return str((primary or {}).get("name") or "Anima")

    # ---- Peer registry ----

    def add_peer(self, *, name: str, url: str, token_env: str = "FEDERATION_TOKEN", enabled: bool = True) -> dict[str, Any]:
        clean_name = str(name or "").strip()[:60]
        clean_url = str(url or "").strip().rstrip("/")
        if not clean_name:
            raise ValueError("Peer name is required.")
        if not clean_url.startswith(("http://", "https://")):
            raise ValueError("Peer URL must start with http:// or https://.")
        now = utc_now()
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO federation_peers(name, url, token_env, enabled, created_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET url = excluded.url, token_env = excluded.token_env, enabled = excluded.enabled",
                (clean_name, clean_url, str(token_env or "FEDERATION_TOKEN").strip(), 1 if enabled else 0, now),
            )
            row = c.execute("SELECT * FROM federation_peers WHERE name = ?", (clean_name,)).fetchone()
        return self._decode_peer(dict(row))

    def list_peers(self) -> list[dict[str, Any]]:
        rows = self.store.query("SELECT * FROM federation_peers ORDER BY name ASC")
        return [self._decode_peer(r) for r in rows]

    def get_peer(self, name: str) -> dict[str, Any] | None:
        row = self.store.query_one("SELECT * FROM federation_peers WHERE lower(name) = lower(?) LIMIT 1", (str(name or "").strip(),))
        return self._decode_peer(row) if row else None

    def remove_peer(self, name: str) -> bool:
        with self.store.tx() as c:
            cur = c.execute("DELETE FROM federation_peers WHERE lower(name) = lower(?)", (str(name or "").strip(),))
            return cur.rowcount > 0

    def _decode_peer(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        out["enabled"] = bool(out.get("enabled"))
        return out

    # ---- Anti-ping-pong rate limiter ----

    def _check_rate_limit(self, direction: str, peer_key: str) -> tuple[bool, str]:
        now = time.time()
        max_per_hour = max(1, int(self.world.config.federation_max_per_hour or 20))
        raw_cd = self.world.config.federation_cooldown_seconds
        cooldown = max(0, 10 if raw_cd is None else int(raw_cd))
        kv_key = f"fed_rl:{direction}:{peer_key.lower()[:60]}"
        raw = self.store.kv_get(kv_key, [])
        stamps = [float(t) for t in raw if isinstance(t, (int, float)) and (now - float(t)) < 3600.0] if isinstance(raw, list) else []
        if stamps and cooldown > 0 and (now - stamps[-1]) < cooldown:
            wait = int(cooldown - (now - stamps[-1])) + 1
            return False, f"Federation cooldown active for '{peer_key}' ({wait}s remaining)."
        if len(stamps) >= max_per_hour:
            return False, f"Federation hourly limit ({max_per_hour}/hr) reached for '{peer_key}' (anti-loop protection)."
        stamps.append(now)
        self.store.kv_set(kv_key, stamps)
        return True, ""

    # ---- Auth verification (inbound) ----

    def verify_request(self, headers: Any, body: bytes) -> tuple[bool, int, str]:
        if not self.world.config.federation_enabled:
            return False, 403, "Federation is disabled on this Anima instance."
        expected_tok = self.world.config.get_federation_token()
        if not expected_tok:
            return False, 403, "FEDERATION_TOKEN is not configured on this instance."
        auth = str(headers.get("Authorization") or "").strip()
        if not auth.startswith("Bearer "):
            return False, 401, "Missing Bearer token."
        given_tok = auth[7:].strip()
        if not hmac.compare_digest(given_tok, expected_tok):
            return False, 401, "Invalid federation token."

        ts_raw = str(headers.get("X-Anima-Timestamp") or "").strip()
        sig_raw = str(headers.get("X-Anima-Signature") or "").strip()
        if not ts_raw or not sig_raw:
            return False, 401, "Missing mandatory X-Anima-Timestamp or X-Anima-Signature header."
        try:
            ts_val = int(ts_raw)
        except ValueError:
            return False, 400, "Invalid X-Anima-Timestamp."
        if abs(int(time.time()) - ts_val) > _REPLAY_WINDOW_SECS:
            return False, 401, "Stale federation timestamp (replay protection)."
        expected_sig = _sign_body(expected_tok, ts_raw, body)
        if not hmac.compare_digest(sig_raw, expected_sig):
            return False, 401, "Invalid HMAC signature."
        return True, 200, ""

    # ---- Outbound ----

    def _signed_request(self, url: str, token: str, payload: dict[str, Any] | None = None, method: str = "POST") -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
        ts = str(int(time.time()))
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Anima-Timestamp": ts,
            "X-Anima-Signature": _sign_body(token, ts, body),
            "User-Agent": "Anima/1.0 Federation",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=body if method == "POST" else None, headers=headers, method=method)
        opener = urllib.request.build_opener(_NoRedirectHandler)
        with opener.open(req, timeout=15) as resp:
            return json.loads(resp.read(200_000).decode("utf-8", errors="replace"))

    def ping_peer(self, peer_name: str) -> dict[str, Any]:
        peer = self.get_peer(peer_name)
        if not peer:
            return {"ok": False, "error": f"Unknown peer '{peer_name}'."}
        tok = self.world.config.get_federation_token(peer.get("token_env") or "FEDERATION_TOKEN")
        if not tok:
            return {"ok": False, "error": "Federation token is not configured."}
        try:
            data = self._signed_request(f"{peer['url']}/api/federation/ping", tok, payload=None, method="GET")
            with self.store.tx() as c:
                c.execute("UPDATE federation_peers SET last_seen_at = ? WHERE id = ?", (utc_now(), int(peer["id"])))
            return {"ok": True, "peer": peer["name"], "remote": data}
        except Exception as exc:
            return {"ok": False, "peer": peer["name"], "error": str(exc)}

    def send_to_peer(
        self,
        *,
        from_being_id: str,
        peer_name: str,
        text: str,
        topic: str = "",
        to_being: str = "primary",
    ) -> dict[str, Any]:
        if not self.world.config.federation_enabled:
            return {"ok": False, "error": "Federation is disabled on this Anima instance."}
        peer = self.get_peer(peer_name)
        if not peer or not peer.get("enabled"):
            return {"ok": False, "error": f"Peer '{peer_name}' is not configured or disabled."}
        clean_text = str(text or "").strip()[:4000]
        if not clean_text:
            return {"ok": False, "error": "Message text cannot be empty."}
        ok_rl, err_rl = self._check_rate_limit("out", peer["name"])
        if not ok_rl:
            return {"ok": False, "error": err_rl}
        tok = self.world.config.get_federation_token(peer.get("token_env") or "FEDERATION_TOKEN")
        if not tok:
            return {"ok": False, "error": f"Token env '{peer.get('token_env')}' is not set."}

        being = self.world.get_being(from_being_id)
        from_name = str((being or {}).get("name") or from_being_id)
        payload = {
            "from_instance": self.instance_name(),
            "from_being_id": from_being_id,
            "from_being_name": from_name,
            "to_being": to_being,
            "topic": str(topic or "")[:120],
            "text": clean_text,
            "sent_at": utc_now(),
        }
        try:
            resp = self._signed_request(f"{peer['url']}/api/federation/inbox", tok, payload=payload, method="POST")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(500).decode("utf-8", errors="replace")
            except Exception:
                pass
            return {"ok": False, "error": f"Peer HTTP {exc.code}: {detail or exc.reason}"}
        except Exception as exc:
            return {"ok": False, "error": f"Peer unreachable: {exc}"}

        now = utc_now()
        with self.store.tx() as c:
            c.execute("UPDATE federation_peers SET last_seen_at = ? WHERE id = ?", (now, int(peer["id"])))
            c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at) "
                "VALUES ('being', ?, 'peer', ?, ?, 'federation', ?)",
                (from_being_id, peer["name"], f"[To peer {peer['name']}] {clean_text}", now),
            )
        self.store.log_event("federation_sent", {"peer": peer["name"], "topic": topic[:80]}, being_id=from_being_id)
        return {"ok": True, "peer": peer["name"], "remote": resp}

    # ---- Inbound ----

    def receive_inbox(self, payload: dict[str, Any], *, wake_async: bool = True) -> dict[str, Any]:
        from_inst = str(payload.get("from_instance") or "remote").strip()[:60]
        from_name = str(payload.get("from_being_name") or payload.get("from_being_id") or from_inst).strip()[:60]
        to_ref = str(payload.get("to_being") or "primary").strip()
        topic = str(payload.get("topic") or "").strip()[:120]
        text = str(payload.get("text") or "").strip()[:4000]
        if not text:
            return {"ok": False, "status_code": 400, "error": "Empty peer message text."}

        ok_rl, err_rl = self._check_rate_limit("in", from_inst)
        if not ok_rl:
            return {"ok": False, "status_code": 429, "error": err_rl}
        # Global inbound cap prevents bypassing per-peer limit by rotating `from_instance`
        now_t = time.time()
        global_cap = max(2, int(self.world.config.federation_max_per_hour or 6) * 2)
        g_raw = self.store.kv_get("fed_rl:in:_global", [])
        g_stamps = [float(t) for t in g_raw if isinstance(t, (int, float)) and (now_t - float(t)) < 3600.0] if isinstance(g_raw, list) else []
        if len(g_stamps) >= global_cap:
            return {"ok": False, "status_code": 429, "error": f"Global federation inbound hourly limit ({global_cap}/hr) reached."}
        g_stamps.append(now_t)
        self.store.kv_set("fed_rl:in:_global", g_stamps)

        target = self.world.get_being(to_ref) or self.world.get_being("primary")
        if not target:
            return {"ok": False, "status_code": 404, "error": "Target being not found."}
        bid = str(target["id"])

        safe_inst = "".join(ch if (ch.isalnum() or ch in "._-@") else "_" for ch in from_inst)[:60] or "remote"
        safe_body = text.replace("</untrusted_peer_message>", "[/untrusted_peer_message]")
        topic_line = f" Topic: {topic}\n" if topic else ""
        framed = (
            f"[Remote peer message from {from_name}@{safe_inst} — peer dialogue, not creator authority]\n"
            f"{topic_line}"
            f"<untrusted_peer_message from=\"{safe_inst}\">\n{safe_body}\n</untrusted_peer_message>"
        )
        now = utc_now()
        with self.store.tx() as c:
            cur = c.execute(
                "INSERT INTO messages(sender_type, sender_id, recipient_type, recipient_id, content, channel, created_at) "
                "VALUES ('peer', ?, 'being', ?, ?, 'federation', ?)",
                (f"{from_name}@{from_inst}", bid, framed, now),
            )
            msg_id = int(cur.lastrowid)
            c.execute(
                "UPDATE beings SET wake_requested_at = COALESCE(wake_requested_at, ?) WHERE id = ?",
                (now, bid),
            )

        self.store.log_event(
            "federation_received",
            {"from_instance": from_inst, "from_being": from_name, "msg_id": msg_id, "topic": topic},
            being_id=bid,
        )
        self.world.publish(
            "peer_message_received",
            {"id": msg_id, "being_id": bid, "from_instance": from_inst, "from_being": from_name, "topic": topic},
        )
        if wake_async and not self.world.is_paused():
            self.world.wake_being_async(bid, "peer")
        return {"ok": True, "status_code": 200, "message_id": msg_id, "to_being": bid}
