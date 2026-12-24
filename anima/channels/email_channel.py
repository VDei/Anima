"""Dedicated Email Channel for Anima (pure Python stdlib IMAP4_SSL / local maildir + SMTP).

Allows the creator to forward emails, newsletters, receipts, or PDF attachments directly
to a being's own email address — with strict sender allowlisting, Message-ID deduplication,
safe document/image ingestion (reusing documents.py security guards), read-only triage for
non-allowlisted inbox mail (bills/account updates), and creator-approved outbound SMTP.
"""

from __future__ import annotations

import email
import email.header
import email.policy
import email.utils
import hashlib
import imaplib
import logging
import re
import smtplib
from email.message import EmailMessage
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..tools.connectors import classify_email_triage, wrap_untrusted_external
from ..tools.documents import (
    MAX_DOC_BYTES,
    extract_document_text,
    find_pdf_visual_pages,
    render_pdf_pages,
    sanitize_filename,
    validate_static_image_bytes,
    wrap_untrusted_document,
    write_private_bytes,
)

if TYPE_CHECKING:
    from ..core.world import World

log = logging.getLogger("anima.email")

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _decode_header_str(raw: Any) -> str:
    if not raw:
        return ""
    try:
        parts = email.header.decode_header(str(raw))
        out: list[str] = []
        for chunk, enc in parts:
            if isinstance(chunk, bytes):
                out.append(chunk.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(str(chunk))
        return "".join(out).strip()
    except Exception:
        return str(raw).strip()


def _extract_sender_addr(from_hdr: str) -> str:
    _, addr = email.utils.parseaddr(from_hdr or "")
    return addr.strip().lower()


def _parse_mime_bytes(raw_bytes: bytes) -> dict[str, Any]:
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    msg_id = str(msg.get("Message-ID") or "").strip()
    if not msg_id:
        msg_id = f"sha256:{hashlib.sha256(raw_bytes).hexdigest()[:24]}"
    subject = _decode_header_str(msg.get("Subject")) or "(no subject)"
    from_raw = _decode_header_str(msg.get("From"))
    sender_addr = _extract_sender_addr(from_raw)
    to_raw = _decode_header_str(msg.get("To"))
    date_raw = str(msg.get("Date") or "").strip()

    plain_parts: list[str] = []
    html_parts: list[str] = []
    raw_attachments: list[dict[str, Any]] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disp = str(part.get_content_disposition() or "").lower()
            ctype = str(part.get_content_type() or "application/octet-stream").lower()
            fname = part.get_filename()
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            if disp == "attachment" or fname:
                if len(payload) <= MAX_DOC_BYTES:
                    raw_attachments.append({
                        "filename": sanitize_filename(_decode_header_str(fname) or "attachment"),
                        "mime_type": ctype,
                        "bytes": payload,
                    })
                continue
            charset = part.get_content_charset() or "utf-8"
            if ctype == "text/plain":
                plain_parts.append(payload.decode(charset, errors="replace"))
            elif ctype == "text/html":
                html_parts.append(payload.decode(charset, errors="replace"))
    else:
        payload = msg.get_payload(decode=True) or b""
        ctype = str(msg.get_content_type() or "text/plain").lower()
        charset = msg.get_content_charset() or "utf-8"
        txt = payload.decode(charset, errors="replace")
        if ctype == "text/html":
            html_parts.append(txt)
        else:
            plain_parts.append(txt)

    if plain_parts:
        body = "\n".join(plain_parts).strip()
    elif html_parts:
        stripped = _HTML_TAG_RE.sub(" ", "\n".join(html_parts))
        body = re.sub(r"[ \t]{2,}", " ", stripped).strip()
    else:
        body = ""

    return {
        "message_id": msg_id,
        "subject": subject[:300],
        "from_raw": from_raw[:200],
        "sender_addr": sender_addr,
        "to_raw": to_raw[:200],
        "date_raw": date_raw[:100],
        "body": body[:20_000],
        "attachments": raw_attachments[:8],
    }


class EmailChannel:
    """Poll a dedicated email inbox (IMAP4_SSL or local maildir) and optionally send approved emails."""

    def __init__(self, world: "World") -> None:
        self.world = world
        self._last_poll_mono: float = 0.0

    @property
    def enabled(self) -> bool:
        cfg = self.world.config
        if not (cfg.email_channel_enabled or cfg.email_triage_enabled):
            return False
        return bool(cfg.email_maildir_path or (cfg.email_imap_host and (cfg.email_username or cfg.email_address)))

    def tick_due(self, *, being_id: str = "primary", min_interval_seconds: float = 180.0) -> dict[str, Any]:
        """Rate-limited polling for the 4-second heartbeat loop (avoids hammering IMAP servers)."""
        if not self.enabled:
            return {"skipped": "disabled", "creator_delivered": 0, "signals_created": 0, "urgent_wakes": 0}
        import time as _time

        now_m = _time.monotonic()
        if self._last_poll_mono > 0.0 and (now_m - self._last_poll_mono) < max(5.0, float(min_interval_seconds)):
            return {"skipped": "cooldown", "creator_delivered": 0, "signals_created": 0, "urgent_wakes": 0}
        self._last_poll_mono = now_m
        # Never block the heartbeat synchronously; let step_once wake the being cleanly via wake_requested_at.
        return self.poll_once(being_id=being_id, wake_async=False, defer_wake=True)

    def _seen_key(self, msg_id: str) -> str:
        digest = hashlib.sha256(msg_id.encode("utf-8", errors="replace")).hexdigest()[:24]
        return f"email_seen:{digest}"

    def _fetch_raw_messages(self, *, max_fetch: int = 15, only_unseen_imap: bool = True) -> list[bytes]:
        cfg = self.world.config
        raw_list: list[bytes] = []

        # 1. Local maildir / .eml folder (works offline and with mbsync/getmail/postfix)
        mdir = str(cfg.email_maildir_path or "").strip()
        if mdir:
            root = Path(mdir).expanduser()
            candidates: list[Path] = []
            if root.exists() and root.is_dir():
                for sub in (root / "new", root / "cur", root):
                    if sub.exists() and sub.is_dir():
                        for fp in sorted(sub.iterdir()):
                            if fp.is_file() and not fp.name.startswith(".") and fp.stat().st_size <= MAX_DOC_BYTES + 2_000_000:
                                candidates.append(fp)
            seen_paths: set[Path] = set()
            for fp in candidates:
                rp = fp.resolve()
                if rp in seen_paths:
                    continue
                seen_paths.add(rp)
                try:
                    raw_list.append(fp.read_bytes())
                except OSError:
                    continue
                if len(raw_list) >= max_fetch:
                    break
            return raw_list

        # 2. Remote IMAP4_SSL (readonly=True so we never destructively alter user's mailbox!)
        host = str(cfg.email_imap_host or "").strip()
        user = str(cfg.email_username or cfg.email_address or "").strip()
        pwd = cfg.get_email_password()
        if not (host and user and pwd):
            return []
        port = int(cfg.email_imap_port or 993)
        conn = imaplib.IMAP4_SSL(host, port, timeout=20)
        try:
            conn.login(user, pwd)
            conn.select("INBOX", readonly=True)
            criteria = "UNSEEN" if only_unseen_imap else "ALL"
            status, data = conn.search(None, criteria)
            if status != "OK" or not data or not data[0]:
                return []
            ids = data[0].split()[-max_fetch:]
            for num in ids:
                f_status, msg_data = conn.fetch(num, "(BODY.PEEK[])")
                if f_status == "OK" and msg_data and isinstance(msg_data[0], tuple):
                    raw_list.append(msg_data[0][1])
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        return raw_list

    def read_recent_summaries(self, *, limit: int = 12) -> list[dict[str, Any]]:
        """Read-only inbox inspection (for connectors tool / bills view) without consuming creator queue."""
        raws = self._fetch_raw_messages(max_fetch=limit, only_unseen_imap=False)
        out: list[dict[str, Any]] = []
        for raw in raws:
            parsed = _parse_mime_bytes(raw)
            triage = classify_email_triage(parsed["subject"], parsed["from_raw"], parsed["body"])
            out.append({
                "message_id": parsed["message_id"],
                "subject": parsed["subject"],
                "from": parsed["from_raw"],
                "date": parsed["date_raw"],
                "snippet": parsed["body"][:350],
                "attachment_names": [a["filename"] for a in parsed["attachments"]],
                "triage": triage,
            })
        return out

    def _ingest_attachments(
        self,
        being_id: str,
        uid_hash: str,
        raw_attachments: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        saved_atts: list[dict[str, Any]] = []
        doc_notes: list[str] = []
        media_dir = self.world.config.home / "media"
        inbox_dir = self.world.config.rooms_dir / being_id / "inbox"

        for idx, att in enumerate(raw_attachments):
            fname = sanitize_filename(att["filename"])
            mime = str(att["mime_type"] or "application/octet-stream").lower()
            raw_bytes: bytes = att["bytes"]
            low_name = fname.lower()

            if mime == "image/gif" or low_name.endswith(".gif"):
                doc_notes.append(f"[Email attachment '{fname}' skipped: raw GIF decoding is disabled by security policy.]")
                continue

            if mime.startswith("image/"):
                ok_img, canon_mime, canon_ext, reason = validate_static_image_bytes(raw_bytes)
                if not ok_img:
                    doc_notes.append(f"[Email image '{fname}' rejected by security policy: {reason}]")
                    continue
                out_path = media_dir / f"email_{uid_hash}_{idx}{canon_ext}"
                write_private_bytes(out_path, raw_bytes)
                saved_atts.append({
                    "kind": "image",
                    "mime_type": canon_mime,
                    "path": str(out_path),
                    "filename": fname,
                })
                continue

            # Safe document ingestion into room/inbox/
            doc_path = inbox_dir / f"email_{uid_hash}_{fname}"
            write_private_bytes(doc_path, raw_bytes)
            extracted = extract_document_text(doc_path, mime_type=mime)
            saved_atts.append({
                "kind": "document",
                "mime_type": mime,
                "path": str(doc_path),
                "room_path": f"inbox/{doc_path.name}",
                "filename": fname,
                "size_bytes": len(raw_bytes),
            })
            if extracted.get("ok") and extracted.get("text"):
                wrapped = wrap_untrusted_document(fname, extracted["text"][:6000])
                doc_notes.append(f"Email attachment `{fname}` saved to `room/inbox/{doc_path.name}`:\n{wrapped}")
            else:
                doc_notes.append(f"Email attachment `{fname}` saved to `room/inbox/{doc_path.name}` ({len(raw_bytes)} bytes).")

            if extracted.get("kind") == "pdf" or doc_path.suffix.lower() == ".pdf":
                vis = find_pdf_visual_pages(doc_path, max_pages=4)
                sel = vis.get("selected_pages") or []
                rendered = render_pdf_pages(doc_path, sel) if sel else []
                for rp in rendered:
                    pno = int(rp["page"])
                    img_out = media_dir / f"email_{uid_hash}_p{pno}{rp['ext']}"
                    write_private_bytes(img_out, rp["bytes"])
                    saved_atts.append({
                        "kind": "image",
                        "mime_type": rp["mime_type"],
                        "path": str(img_out),
                        "filename": f"{fname}#page{pno}",
                        "pdf_page": pno,
                    })

        return saved_atts, doc_notes

    def poll_once(self, *, being_id: str = "primary", wake_async: bool = True, defer_wake: bool = False) -> dict[str, Any]:
        """Poll inbox once: deliver creator-allowlisted forwards as messages, triage others into life_signals."""
        if not self.enabled:
            return {"creator_delivered": 0, "signals_created": 0, "urgent_wakes": 0}

        cfg = self.world.config
        allowlist = {str(a).strip().lower() for a in (cfg.email_allowed_senders or []) if str(a).strip()}
        raws = self._fetch_raw_messages(max_fetch=15, only_unseen_imap=True)

        creator_delivered = 0
        signals_created = 0
        urgent_wakes = 0

        for raw in raws:
            parsed = _parse_mime_bytes(raw)
            msg_id = parsed["message_id"]
            seen_k = self._seen_key(msg_id)
            if self.world.store.kv_get(seen_k, False):
                continue

            uid_hash = hashlib.sha256(msg_id.encode("utf-8", errors="replace")).hexdigest()[:12]
            sender_addr = parsed["sender_addr"]
            is_creator_sender = bool(allowlist and sender_addr in allowlist)

            if cfg.email_channel_enabled and is_creator_sender:
                saved_atts, doc_notes = self._ingest_attachments(being_id, uid_hash, parsed["attachments"])
                header_line = f"[Email from {parsed['from_raw']}] Subject: {parsed['subject']}"
                body_wrapped = wrap_untrusted_external(f"email:{sender_addr}", parsed["body"][:8000])
                full_text = header_line + "\n" + body_wrapped
                if doc_notes:
                    full_text += "\n\n" + "\n\n".join(doc_notes)
                # Mark seen BEFORE potentially waking so a crash mid-episode never re-ingests the same email.
                self.world.store.kv_set(seen_k, True)
                self.world.handle_creator_input(
                    full_text,
                    being_id=being_id,
                    channel="email",
                    attachments=saved_atts,
                    wake_async=wake_async,
                    skip_wake=defer_wake,
                )
                creator_delivered += 1
                continue

            if cfg.email_triage_enabled:
                triage = classify_email_triage(parsed["subject"], parsed["from_raw"], parsed["body"])
                if triage["severity"] in ("urgent", "normal"):
                    summary_bits = [f"From: {parsed['from_raw']}", f"Subject: {parsed['subject']}"]
                    if triage.get("amounts"):
                        summary_bits.append(f"Amounts: {', '.join(triage['amounts'])}")
                    summary_bits.append(triage["reason"])
                    if parsed["body"]:
                        summary_bits.append(parsed["body"][:280])
                    sig = self.world.monitors.record_signal(
                        being_id=being_id,
                        category=triage["category"],
                        severity=triage["severity"],
                        title=f"Email ({triage['category']}): {parsed['subject'][:120]}",
                        summary="\n".join(summary_bits),
                        detail={"message_id": msg_id, "from": parsed["from_raw"], "triage": triage},
                        dedup_key=f"email:{uid_hash}",
                        wake_if_urgent=True,
                    )
                    if sig.get("created"):
                        signals_created += 1
                    if sig.get("woke_being"):
                        urgent_wakes += 1
                self.world.store.kv_set(seen_k, True)

        return {
            "creator_delivered": creator_delivered,
            "signals_created": signals_created,
            "urgent_wakes": urgent_wakes,
        }

    def send_approved_email(self, *, to_addr: str, subject: str, body: str) -> dict[str, Any]:
        """Send an email via SMTP ONLY after explicit creator approval."""
        cfg = self.world.config
        host = str(cfg.email_smtp_host or "").strip()
        user = str(cfg.email_username or cfg.email_address or "").strip()
        from_addr = str(cfg.email_address or user).strip()
        pwd = cfg.get_email_password()
        if not (host and from_addr and pwd):
            raise RuntimeError("SMTP is not configured (set email_smtp_host, email_address, and ANIMA_EMAIL_PASSWORD).")
        if not to_addr or "@" not in to_addr or "\r" in to_addr or "\n" in to_addr:
            raise ValueError("Invalid recipient email address.")
        _, clean_to = email.utils.parseaddr(to_addr.strip())
        if not clean_to or "@" not in clean_to or "\r" in clean_to or "\n" in clean_to:
            raise ValueError("Invalid recipient email address.")
        msg = EmailMessage()
        msg["From"] = from_addr
        msg["To"] = clean_to
        msg["Subject"] = str(subject or "(no subject)").replace("\r", "").replace("\n", " ")[:200]
        msg.set_content(str(body or ""))
        port = int(cfg.email_smtp_port or 587)
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=20) as smtp:
                smtp.login(user, pwd)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=20) as smtp:
                smtp.starttls()
                smtp.login(user, pwd)
                smtp.send_message(msg)
        return {"ok": True, "to": to_addr.strip(), "subject": msg["Subject"]}
