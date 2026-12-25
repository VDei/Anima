"""Dedicated Email Channel for Anima (pure Python stdlib IMAP4_SSL / local maildir + SMTP).

Allows the creator to forward emails, newsletters, receipts, or PDF attachments directly
to a being's own email address — with strict sender allowlisting, Message-ID deduplication,
safe document/image ingestion (reusing documents.py security guards), read-only triage for
non-allowlisted inbox mail (bills/account updates), and creator-approved outbound SMTP.
"""

from __future__ import annotations

import base64
import email
import email.errors
import email.header
import email.policy
import email.utils
import hashlib
import html
import imaplib
import itertools
import logging
import os
import quopri
import re
import smtplib
import ssl
import stat
import time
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
    same_download,
    storage_basename,
    save_download,
    inspect_download,
    validate_static_image_bytes,
    wrap_untrusted_document,
)

if TYPE_CHECKING:
    from ..core.world import World

log = logging.getLogger("anima.email")

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _decode_text(payload: bytes, charset: str | None) -> str:
    try:
        return payload.decode(charset or "utf-8", errors="replace")
    except (LookupError, UnicodeError, ValueError):
        # Legacy mail clients sometimes declare non-codecs such as unknown-8bit.
        return payload.decode("utf-8", errors="replace")


def _decode_header_str(raw: Any) -> str:
    if not raw:
        return ""
    try:
        parts = email.header.decode_header(str(raw))
        out: list[str] = []
        for chunk, enc in parts:
            if isinstance(chunk, bytes):
                out.append(_decode_text(chunk, enc))
            else:
                out.append(str(chunk))
        return "".join(out).strip()
    except Exception:
        return str(raw).strip()


def _extract_sender_addrs(msg: Any) -> tuple[str, bool]:
    """Return (sender_email_lower, is_single_unambiguous_sender).

    Rejects multi-From headers and multi-address From fields for creator-authority checks.
    """
    from_headers = msg.get_all("From", []) or []
    decoded_headers = [_decode_header_str(h) for h in from_headers]
    addrs = [
        addr.strip().lower()
        for _, addr in email.utils.getaddresses(decoded_headers)
        if addr and "@" in addr
    ]
    is_single = len(from_headers) == 1 and len(addrs) == 1
    return (addrs[0] if addrs else ""), is_single


def _parse_mime_bytes(raw_bytes: bytes) -> dict[str, Any]:
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    msg_id = str(msg.get("Message-ID") or "").strip()
    synthetic_id = not msg_id
    if not msg_id:
        msg_id = f"sha256:{hashlib.sha256(raw_bytes).hexdigest()[:24]}"
    subject = (_decode_header_str(msg.get("Subject")) or "(no subject)").replace("\r", " ").replace("\n", " ").strip()
    from_raw = _decode_header_str(msg.get("From")).replace("\r", " ").replace("\n", " ").strip()
    sender_addr, single_sender = _extract_sender_addrs(msg)
    to_raw = _decode_header_str(msg.get("To")).replace("\r", " ").replace("\n", " ").strip()
    date_raw = str(msg.get("Date") or "").strip()

    raw_attachments: list[dict[str, Any]] = []
    oversized = excess = 0

    # MIME walks descend into attached letters. Keep each forwarded message
    # intact, without treating its text or files as part of the cover letter.
    def read_part(part) -> tuple[str, bool, str]:
        nonlocal oversized, excess
        disp = str(part.get_content_disposition() or "").lower()
        ctype = str(part.get_content_type() or "application/octet-stream").lower()
        fname = part.get_filename()
        # Inline parts can have just a Content-ID. Preserve all non-body
        # leaves, including unnamed attachments with no disposition.
        if (not fname and not part.is_multipart()
                and (disp == "attachment" or ctype not in ("text/plain", "text/html"))):
            ext = {
                "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif",
                "application/pdf": "pdf", "application/json": "json", "text/csv": "csv",
                "text/plain": "txt", "text/html": "html", "text/calendar": "ics",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
                "application/vnd.oasis.opendocument.text": "odt",
            }.get(ctype, "bin")
            fname = f"inline-{len(raw_attachments) + 1}.{ext}"
        attached = disp == "attachment" or bool(fname)
        if part.is_multipart():
            if ctype in ("message/rfc822", "message/global"):
                enclosed = part.get_payload(0)
                payload = enclosed.as_bytes()
                # Some clients transfer-encode the entire forwarded message.
                # The stdlib exposes that encoded payload as a nested message.
                encoding = str(part.get("Content-Transfer-Encoding") or "").strip().lower()
                if encoding == "base64" and not enclosed.keys():
                    try:
                        payload = base64.b64decode(b"".join(payload.split()), validate=True)
                    except ValueError:
                        pass  # Keep the original data and the cover letter.
                elif encoding == "quoted-printable":
                    payload = quopri.decodestring(payload)
                fname = fname or "forwarded.eml"
                attached = True
            elif attached:
                payload = part.as_bytes()
                fname = fname or "attachment.mime"
            else:
                # Only alternatives are duplicate representations. A mixed
                # container can include a correction in a different format.
                parts = [read_part(child) for child in part.get_payload()]
                bodies = [entry for entry in parts if entry[0].strip()]
                if ctype == "multipart/alternative":
                    return next((entry for entry in bodies if entry[1]), bodies[0] if bodies else ("", False, ""))
                # Historical receipts used LF *between* parts even in
                # SMTP messages whose individual parts used CRLF.
                return ("\n".join(entry[0] for entry in bodies), any(entry[1] for entry in bodies),
                        "\n".join(entry[2] for entry in bodies))
        else:
            payload = part.get_payload(decode=True)
            if payload is None:
                return "", False, ""
        if attached:
            if len(payload) > MAX_DOC_BYTES:
                oversized += 1
            elif len(raw_attachments) >= 8:
                excess += 1
            else:
                raw_attachments.append({
                    "filename": sanitize_filename(_decode_header_str(fname) or "attachment"),
                    "mime_type": ctype,
                    "bytes": payload,
                    "transport_text": (ctype.startswith("text/") and
                                       str(part.get("Content-Transfer-Encoding") or "7bit").strip().lower()
                                       in ("7bit", "8bit", "quoted-printable")),
                })
            return "", False, ""
        charset = part.get_content_charset() or "utf-8"
        if ctype not in ("text/plain", "text/html"):
            return "", False, ""
        text = _decode_text(payload, charset)
        if ctype == "text/html":
            text = re.sub(r"[ \t]{2,}", " ", html.unescape(_HTML_TAG_RE.sub(" ", text)))
        encoding = str(part.get("Content-Transfer-Encoding") or "").strip().lower()
        smtp_text = text if encoding == "base64" else text.replace("\r\n", "\n").replace("\n", "\r\n")
        return text, ctype == "text/plain", smtp_text

    body, _, smtp_body = read_part(msg)

    omissions = []
    if oversized:
        omissions.append(f"{oversized} attachment(s) exceeded the file size limit.")
    if excess:
        omissions.append(f"{excess} attachment(s) exceeded the eight-attachment limit.")
    return {
        "message_id": msg_id,
        "synthetic_id": synthetic_id,
        "subject": subject[:300] + ("… [truncated]" if len(subject) > 300 else ""),
        "from_raw": from_raw[:200],
        "sender_addr": sender_addr,
        "single_sender": single_sender,
        "to_raw": to_raw[:200],
        "date_raw": date_raw[:100],
        "body": body.strip(),
        "smtp_body": smtp_body.strip(),
        "attachments": raw_attachments,
        "omissions": omissions,
    }


def _parse_entry(raw: bytes) -> dict[str, Any] | None:
    try:
        return _parse_mime_bytes(raw)
    except (email.errors.MessageError, LookupError, ValueError, TypeError, RecursionError) as exc:
        # Only skip structural MIME failures. Fetch and storage errors must retry.
        log.warning("Skipping malformed message %s (%s)", hashlib.sha256(raw).hexdigest()[:12], type(exc).__name__)
        return None


class EmailChannel:
    """Poll a dedicated email inbox (IMAP4_SSL or local maildir) and optionally send approved emails."""

    def __init__(self, world: "World") -> None:
        self.world = world
        self._last_poll_mono: float = 0.0

    @property
    def enabled(self) -> bool:
        cfg = self.world.config
        # A missing password must still produce a diagnostic on a requested poll.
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

    def _file_seen_key(self, rp: Path, st: os.stat_result) -> str:
        # A sync client may preserve size and mtime while replacing the
        # file or rewriting it in place. The decoded receipt remains the
        # authority when metadata changes without any change to the mail.
        sig = f"{rp}:{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}:{st.st_size}:{st.st_mtime_ns}"
        return f"email_file_seen:{hashlib.sha256(sig.encode('utf-8', errors='replace')).hexdigest()[:24]}"

    def _allow_triage_urgent_wake(self, sender_addr: str) -> bool:
        """Rate-limit urgent email-triage wakes (max 3/hr per sender, 6/hr global) to block wake-DoS."""
        now_ts = time.time()
        cutoff = now_ts - 3600.0
        sender_hash = hashlib.sha256((sender_addr or "unknown").encode("utf-8", errors="replace")).hexdigest()[:16]
        k_sender = f"email_triage_wake_rl:{sender_hash}"
        k_global = "email_triage_wake_rl:__global__"
        with self.world.store.tx():
            s_hits = [float(t) for t in (self.world.store.kv_get(k_sender, []) or []) if float(t) >= cutoff]
            g_hits = [float(t) for t in (self.world.store.kv_get(k_global, []) or []) if float(t) >= cutoff]
            if len(s_hits) >= 3 or len(g_hits) >= 6:
                self.world.store.kv_set(k_sender, s_hits)
                self.world.store.kv_set(k_global, g_hits)
                return False
            s_hits.append(now_ts)
            g_hits.append(now_ts)
            self.world.store.kv_set(k_sender, s_hits)
            self.world.store.kv_set(k_global, g_hits)
            return True

    def _fetch_entries(
        self,
        *,
        max_fetch: int = 15,
        only_unseen_imap: bool = True,
        skip_seen: bool = False,
        warnings: list[str] | None = None,
    ) -> tuple[list[tuple[bytes, str]], dict[str, Any] | None]:
        cfg = self.world.config
        entries: list[tuple[bytes, str]] = []
        max_raw_bytes = MAX_DOC_BYTES + 2_000_000

        def warn(reason: str) -> None:
            if warnings is not None and reason not in warnings:
                warnings.append(reason)

        # 1. Local maildir / .eml folder (works offline and with mbsync/getmail/postfix)
        mdir = str(cfg.email_maildir_path or "").strip()
        if mdir:
            root = Path(mdir).expanduser()
            incremental = only_unseen_imap and skip_seen
            candidates: list[tuple[int, str, Path, str]] = []
            seen_paths: set[Path] = set()
            try:
                root_files = list(root.iterdir())
            except OSError:
                warn("Mailbox folder unavailable.")
                return [], None
            maildir = False
            for sub in (root / "new", root / "cur", root):
                try:
                    if sub == root:
                        paths = root_files
                    else:
                        # Optional folders absent from the initial listing are
                        # normal. Losing a listed folder midway is a read gap.
                        if sub not in root_files or not stat.S_ISDIR(sub.stat().st_mode):
                            continue
                        maildir = True
                        paths = list(sub.iterdir())
                except OSError:
                    warn("Partial inbox. A mailbox folder could not be checked.")
                    if incremental:
                        return [], None
                    continue
                for fp in paths:
                    # Maildir indexes live beside new/ and cur/. Only .eml
                    # imports are letters at the root of a structured mailbox.
                    if fp.name.startswith(".") or (maildir and sub == root and fp.suffix.lower() != ".eml"):
                        continue
                    try:
                        st = fp.stat()
                        if not stat.S_ISREG(st.st_mode):
                            continue
                        rp = fp.resolve()
                        if rp in seen_paths:
                            continue
                    except OSError as exc:
                        warn("Partial inbox. Some files could not be checked.")
                        # We do not know this item's position. A client
                        # may just have moved it between new/ and cur/.
                        if incremental and not (isinstance(exc, FileNotFoundError) and os.path.islink(fp)):
                            return [], None
                        continue
                    if st.st_size > max_raw_bytes:
                        warn("Partial inbox. A message exceeded the size limit.")
                        continue
                    seen_paths.add(rp)
                    candidates.append((st.st_mtime_ns, fp.name, rp, self._file_seen_key(rp, st)))
            # Deliver corrections after the instructions they amend, across
            # batch boundaries too. Read-only previews show newest mail first.
            candidates.sort(key=lambda item: (item[0], item[1], str(item[2])), reverse=not incremental)
            for _, _, rp, fkey in candidates:
                if skip_seen and self.world.store.kv_get(fkey, False):
                    continue
                try:
                    data = rp.read_bytes()
                    if self._file_seen_key(rp, rp.stat()) != fkey:
                        warn("Partial inbox. A message changed while it was being read.")
                        if incremental:
                            break
                        continue
                    entries.append((data, fkey))
                except OSError:
                    warn("Partial inbox. Some files could not be read.")
                    if incremental:
                        break  # Only deliver the ordered prefix before the gap.
                    continue
                if len(entries) >= max_fetch:
                    break
            return entries, None

        # 2. Remote IMAP4_SSL (readonly=True, verified TLS, UID cursor + RFC822.SIZE guard)
        host = str(cfg.email_imap_host or "").strip()
        user = str(cfg.email_username or cfg.email_address or "").strip()
        pwd = cfg.get_email_password()
        if not (host and user and pwd):
            warn("Inbox unavailable. IMAP settings are incomplete.")
            return [], None
        port = int(cfg.email_imap_port or 993)
        ctx = ssl.create_default_context()
        conn = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=20)
        cursor_update: dict[str, Any] | None = None
        try:
            conn.login(user, pwd)
            selected = conn.select("INBOX", readonly=True)
            if isinstance(selected, tuple) and selected[0] != "OK":
                warn("Inbox unavailable. Could not select the mailbox.")
                return [], None
            uv_code, uv_vals = conn.response("UIDVALIDITY")
            uidvalidity = ""
            if uv_vals and uv_vals[0]:
                uv_raw = uv_vals[0]
                uidvalidity = uv_raw.decode("ascii", errors="replace").strip() if isinstance(uv_raw, bytes) else str(uv_raw).strip()
            cursor_key = f"email_imap_cursor:{hashlib.sha256(f'{host}:{port}:{user}'.encode('utf-8')).hexdigest()[:16]}"
            saved_cursor = self.world.store.kv_get(cursor_key, {}) if (only_unseen_imap and skip_seen) else {}
            last_uid = 0
            if isinstance(saved_cursor, dict) and str(saved_cursor.get("uidvalidity") or "") == uidvalidity:
                try:
                    last_uid = int(saved_cursor.get("last_uid") or 0)
                except (TypeError, ValueError):
                    last_uid = 0

            if only_unseen_imap and skip_seen and last_uid > 0:
                status, data = conn.uid("SEARCH", None, "UID", f"{last_uid + 1}:*", "UNSEEN")
            else:
                criteria = "UNSEEN" if only_unseen_imap else "ALL"
                status, data = conn.uid("SEARCH", None, criteria)
            if status != "OK" or not data or data[0] is None:
                warn("Inbox unavailable. IMAP search failed.")
                return [], None

            uids_raw = data[0].split()
            parsed_uids: list[int] = []
            for u in uids_raw:
                try:
                    uid_int = int(u)
                    if not (only_unseen_imap and skip_seen and uid_int <= last_uid):
                        parsed_uids.append(uid_int)
                except ValueError:
                    warn("Partial inbox. Invalid IMAP search result.")
                    continue
            if not parsed_uids:
                return [], None
            # For incremental polling, advance chronologically from oldest unseen; for recent summaries, take newest.
            parsed_uids.sort()
            batch = parsed_uids[:max_fetch] if (only_unseen_imap and skip_seen) else parsed_uids[-max_fetch:][::-1]
            max_seen_uid = last_uid
            for uid_int in batch:
                uid_str = str(uid_int)
                # Guard against huge attachments before downloading full message body
                sz_status, sz_data = conn.uid("FETCH", uid_str, "(RFC822.SIZE)")
                msg_size: int | None = None
                if sz_status == "OK" and sz_data:
                    sz_blob = b" ".join(
                        item if isinstance(item, bytes) else (item[0] if isinstance(item, tuple) and isinstance(item[0], bytes) else b"")
                        for item in sz_data
                    )
                    m_sz = re.search(rb"RFC822\.SIZE\s+(\d+)", sz_blob)
                    if m_sz:
                        msg_size = int(m_sz.group(1))
                if msg_size is None:
                    warn("Partial inbox. Message size unavailable.")
                    if only_unseen_imap and skip_seen:
                        log.warning("IMAP size unavailable at UID %s, retrying next poll", uid_int)
                        break
                    continue
                if msg_size == 0:
                    # An explicitly empty message has no body to retry.
                    max_seen_uid = max(max_seen_uid, uid_int)
                    continue
                if msg_size > max_raw_bytes:
                    warn("Partial inbox. A message exceeded the size limit.")
                    log.warning("Skipping oversized IMAP message UID %s (%s bytes)", uid_int, msg_size)
                    max_seen_uid = max(max_seen_uid, uid_int)
                    continue
                f_status, msg_data = conn.uid("FETCH", uid_str, "(BODY.PEEK[])")
                body = next((
                    item[1] for item in (msg_data or [])
                    if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray))
                ), None)
                if f_status != "OK" or not body:
                    warn("Partial inbox. A message could not be retrieved.")
                    # Do not let a subsequent success move the UID cursor past a gap.
                    if only_unseen_imap and skip_seen:
                        log.warning("IMAP fetch incomplete at UID %s, retrying next poll", uid_int)
                        break
                    continue
                if len(body) <= max_raw_bytes:
                    entries.append((bytes(body), ""))
                else:
                    warn("Partial inbox. A message exceeded the size limit.")
                    log.warning("Skipping oversized IMAP body UID %s", uid_int)
                max_seen_uid = max(max_seen_uid, uid_int)
            if only_unseen_imap and skip_seen and max_seen_uid > last_uid:
                cursor_update = {"key": cursor_key, "uidvalidity": uidvalidity, "last_uid": max_seen_uid,
                                 "previous": saved_cursor}
        finally:
            try:
                conn.logout()
            except Exception:
                try:
                    conn.shutdown()
                except Exception:
                    pass
        return entries, cursor_update

    def _fetch_raw_messages(self, *, max_fetch: int = 15, only_unseen_imap: bool = True) -> list[bytes]:
        entries, _ = self._fetch_entries(max_fetch=max_fetch, only_unseen_imap=only_unseen_imap, skip_seen=False)
        return [raw for raw, _ in entries]

    def read_recent_summaries(self, *, limit: int = 12, warnings: list[str] | None = None) -> list[dict[str, Any]]:
        """Read-only inbox inspection (for connectors tool / bills view) without consuming creator queue."""
        source = self.mailbox_key()
        cfg = self.world.config
        enabled = cfg.email_channel_enabled
        entries, _ = self._fetch_entries(max_fetch=limit, only_unseen_imap=False, warnings=warnings)
        cfg.refresh()
        if not cfg.connectors_enabled or self.mailbox_key() != source or (enabled and not cfg.email_channel_enabled):
            if warnings is not None:
                warnings.append("Inbox unavailable. Settings changed during the scan.")
            return []
        out: list[dict[str, Any]] = []
        for raw, _ in entries:
            parsed = _parse_entry(raw)
            if parsed is None:
                if warnings is not None and "Partial inbox. Invalid message." not in warnings:
                    warnings.append("Partial inbox. Invalid message.")
                continue
            if warnings is not None:
                warnings.extend(parsed["omissions"])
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

    def _creator_body(
        self, recipient: str, uid_hash: str, body: str, files: list[dict[str, Any]], pending: dict[Path, bytes],
    ) -> str:
        """Show both ends of a long letter and keep a readable copy in the recipient's room."""
        if len(body) <= 8000:
            return body
        inbox = self.world.config.rooms_dir / recipient / "inbox"
        # Even with four-byte Unicode, each part fits BeingRoom.MAX_FILE_BYTES.
        from ..core.being import BeingRoom
        chunk = BeingRoom.MAX_FILE_BYTES // 4
        paths = []
        for index, start in enumerate(range(0, len(body), chunk), 1):
            data = body[start:start + chunk].encode("utf-8")
            dest = save_download(inbox, f"email_{uid_hash}_body_{index:03d}.txt", data, pending=pending)
            paths.append(f"inbox/{dest.name}")
            files.append({"kind": "document", "mime_type": "text/plain", "path": str(dest),
                          "room_path": paths[-1], "filename": dest.name, "size_bytes": len(data)})
        return (f"[Preview only. Read the full email before acting with room_file: {', '.join(paths)}]\n"
                + body[:6000] + "\n[... middle omitted ...]\n" + body[-2000:])

    def _ingest_attachments(
        self,
        being_id: str,
        uid_hash: str,
        raw_attachments: list[dict[str, Any]],
        pending: dict[Path, bytes],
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
                out_path = save_download(media_dir, f"email_{uid_hash}_{idx}{canon_ext}", raw_bytes, pending=pending)
                saved_atts.append({
                    "kind": "image",
                    "mime_type": canon_mime,
                    "path": str(out_path),
                    "filename": fname,
                })
                continue

            # Safe document ingestion into room/inbox/
            doc_path = save_download(inbox_dir, f"email_{uid_hash}_{idx}_{fname}", raw_bytes, pending=pending)
            with inspect_download(doc_path, raw_bytes) as source:
                extracted = extract_document_text(source, mime_type=mime)
                rendered = []
                if extracted.get("kind") == "pdf" or doc_path.suffix.lower() == ".pdf":
                    vis = find_pdf_visual_pages(source, max_pages=4)
                    sel = vis.get("selected_pages") or []
                    rendered = render_pdf_pages(source, sel) if sel else []
            saved_atts.append({
                "kind": "document",
                "mime_type": mime,
                "path": str(doc_path),
                "room_path": f"inbox/{doc_path.name}",
                "filename": fname,
                "size_bytes": len(raw_bytes),
            })
            if extracted.get("ok") and extracted.get("text"):
                suffix = "\n[Preview truncated. Read the saved file for more.]" if (
                    len(extracted["text"]) > 6000 or extracted.get("truncated")
                ) else ""
                wrapped = wrap_untrusted_document(fname, extracted["text"][:6000] + suffix)
                doc_notes.append(f"Email attachment `{fname}` saved to `inbox/{doc_path.name}`:\n{wrapped}")
            else:
                doc_notes.append(f"Email attachment `{fname}` saved to `inbox/{doc_path.name}` ({len(raw_bytes)} bytes).")

            if rendered:
                for rp in rendered:
                    pno = int(rp["page"])
                    img_out = save_download(media_dir, f"email_{uid_hash}_{idx}_p{pno}{rp['ext']}", rp["bytes"], pending=pending)
                    saved_atts.append({
                        "kind": "image",
                        "mime_type": rp["mime_type"],
                        "path": str(img_out),
                        "filename": f"{fname}#page{pno}",
                        "pdf_page": pno,
                    })

        return saved_atts, doc_notes

    def mailbox_key(self) -> str:
        cfg = self.world.config
        folder = str(cfg.email_maildir_path or "").strip()
        if folder:
            source = ("maildir", str(Path(folder).expanduser().resolve()))
        else:
            source = ("imap", str(cfg.email_imap_host or "").strip().lower(), int(cfg.email_imap_port or 993),
                      str(cfg.email_username or cfg.email_address or "").strip())
        return hashlib.sha256(repr(source).encode()).hexdigest()

    def is_creator_address(self, address: str) -> bool:
        return bool(address) and address.lower() in {
            str(a).strip().lower() for a in (self.world.config.email_allowed_senders or [])
        }

    def _legacy_multipart_seen(self, identity: tuple, attachments: list[dict], parts: list,
                               alternatives: list, reencoded: list[int]) -> bool:
        """Old receipts normalized each unencoded text part independently.

        An import can change the encoding of any subset of the eight files.
        Hash the common (potentially large) body once, preserving the old
        repr((*identity, files)) format. Never normalize binary payloads.
        """
        prefix = hashlib.sha256((repr(identity)[:-1] + ", ").encode("utf-8", errors="replace"))
        options = [tuple(dict.fromkeys(pair)) for pair in zip(parts, alternatives)]
        for candidate in itertools.product(*options):
            if candidate == tuple(parts):
                continue
            digest = prefix.copy()
            digest.update((repr(list(candidate)) + ")").encode("utf-8", errors="replace"))
            key = "email_seen:" + digest.hexdigest()[:24]
            changed = [i for i in reencoded if candidate[i] != parts[i]]
            if self._matches_legacy_text(key, attachments, changed):
                return True
        return False

    def _matches_legacy_text(self, key: str, attachments: list[dict], indices: list[int]) -> bool:
        """Older importers recorded only LF hashes for 7bit/8bit text.

        Check actual creator files before treating a base64 reimport as
        identical. Triage stored only a notice, so compare its receipt.
        """
        if not self.world.store.kv_get(key, False):
            return False
        if not indices:
            return True
        uid = key.split(":", 1)[1][:12]
        # A triage notice can be pruned after 30 days. Creator letters
        # and their attachment paths are durable, so use those to tell
        # which receipts have actual bytes available for comparison.
        if not self.world.store.query_one(
            "SELECT 1 FROM messages WHERE channel='email' AND sender_type='creator' "
            "AND instr(attachments, ?) > 0 LIMIT 1", (f"email_{uid}_",),
        ):
            return True
        inbox = self.world.config.rooms_dir / "primary" / "inbox"
        for index in indices:
            attachment = attachments[index]
            filename = sanitize_filename(attachment["filename"])
            name = storage_basename(f"email_{uid}_{index}_{filename}")
            if not same_download(inbox / name, attachment["bytes"]):
                return False
        return True

    def poll_once(self, *, being_id: str = "primary", wake_async: bool = True, defer_wake: bool = False) -> dict[str, Any]:
        """Poll inbox once: deliver creator-allowlisted forwards as messages, triage others into life_signals."""
        cfg = self.world.config
        cfg.refresh()
        if not self.enabled:
            return {"skipped": "disabled", "creator_delivered": 0, "signals_created": 0, "urgent_wakes": 0}

        source = self.mailbox_key()
        channels = (cfg.email_channel_enabled, cfg.email_triage_enabled)
        warnings = []
        entries, cursor_update = self._fetch_entries(max_fetch=15, only_unseen_imap=True, skip_seen=True, warnings=warnings)

        creator_delivered = 0
        signals_created = 0
        urgent_wakes = 0

        def still_current() -> bool:
            cfg.refresh()
            return (self.enabled and source == self.mailbox_key()
                    and channels == (cfg.email_channel_enabled, cfg.email_triage_enabled))

        route_changed = False
        for raw, fkey in entries:
            if not still_current():
                route_changed = True
                break
            parsed = _parse_entry(raw)
            if parsed is None:
                if fkey:
                    self.world.store.kv_set(fkey, True)
                continue
            msg_id = parsed["message_id"]
            # Message-ID may be reused by an importer or unrelated sender.
            # Compare the decoded message, not mutable transport headers or
            # random MIME boundaries. Moving the same mail from new/ to cur/
            # should not trigger another wake.
            # Maildir importers can rewrite line endings of unencoded
            # text, including calendar invitations. Only normalize receipt
            # comparisons. Preserve the file data and compare binary and
            # base64 payloads byte for byte.
            parts, originals, smtp_parts = [], [], []
            alternatives, reencoded = [], []
            for index, attachment in enumerate(parsed["attachments"]):
                data = attachment["bytes"]
                lf_data = smtp_data = data
                if attachment.get("transport_text"):
                    lf_data = data.replace(b"\r\n", b"\n")
                    smtp_data = lf_data.replace(b"\n", b"\r\n")
                digests = {blob: hashlib.sha256(blob).hexdigest() for blob in {data, lf_data, smtp_data}}
                for group, blob in ((parts, lf_data), (originals, data), (smtp_parts, smtp_data)):
                    group.append((attachment["filename"], attachment["mime_type"], digests[blob]))
                alternatives.append(smtp_parts[-1])
                if (not attachment.get("transport_text") and attachment["mime_type"].startswith("text/")
                        and b"\r\n" in data):
                    reencoded.append(index)
                    alternatives[-1] = (*parts[-1][:2], hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest())
            body_lf = parsed["body"].replace("\r\n", "\n")
            ids = [msg_id]
            if parsed.get("synthetic_id"):
                lf = raw.replace(b"\r\n", b"\n")
                # No stable Message-ID. Use decoded message fields, including
                # attachment hashes, rather than mutable headers and MIME
                # boundaries. Still recognize the old raw-message receipts.
                ids = ["", msg_id] + ["sha256:" + hashlib.sha256(data).hexdigest()[:24]
                                      for data in (lf, lf.replace(b"\n", b"\r\n"))]

            def identity(mid: str, text: str) -> tuple:
                return (source, mid, parsed["from_raw"], parsed["sender_addr"], parsed["single_sender"],
                        parsed["to_raw"], parsed["date_raw"], parsed["subject"], text, parsed["omissions"])

            def receipt(mid: str, text: str, files: list) -> str:
                return self._seen_key(repr((*identity(mid, text), files)))

            seen_k = receipt(ids[0], body_lf, parts)
            # A mail client can re-encode an identical decoded attachment
            # as base64. Save both its exact and transport-normalized receipt
            # atomically so concurrent readers agree in either order.
            keys = (seen_k,)
            if originals != parts:
                keys += (receipt(ids[0], body_lf, originals),)
            if fkey:
                keys += (fkey,)
            variants = {body_lf, parsed["body"], parsed.get("smtp_body", body_lf), body_lf.replace("\n", "\r\n")}
            canonical = tuple(parts)
            file_variants = {canonical, tuple(originals), tuple(smtp_parts)}
            legacy = (receipt(mid, text, list(files)) for mid in set(ids) for text in variants
                      for files in file_variants if mid != ids[0] or text != body_lf or files != canonical)
            seen = self.world.store.kv_get(seen_k, False) or any(self.world.store.kv_get(k, False) for k in legacy)
            if not seen and alternatives != parts:
                seen = any(self._legacy_multipart_seen(identity(mid, body_lf), parsed["attachments"], parts,
                                                       alternatives, reencoded) for mid in set(ids))
            # Earlier builds remembered only the Message-ID. Such a receipt stands for one letter.
            former = self._seen_key(msg_id)
            if seen or self.world.store.kv_get(former, False):
                with self.world.store.tx() as c:
                    c.execute("DELETE FROM kv WHERE key=?", (former,))
                    for key in keys:
                        if not self.world.store.kv_get(key, False):
                            self.world.store.kv_set(key, True)
                continue

            uid_hash = seen_k.split(":", 1)[1][:12]
            sender_addr = parsed["sender_addr"]
            # Mailbox I/O may outlive edits made by the UI or another process.
            # Classify each entry using the settings current at delivery.
            is_creator_sender = bool(parsed.get("single_sender") and self.is_creator_address(sender_addr))

            if cfg.email_channel_enabled and is_creator_sender:
                # There is one shared creator inbox. A monitor's owner only
                # selects the recipient of non-creator triage signals.
                recipient = "primary"
                pending: dict[Path, bytes] = {}
                saved_atts, doc_notes = self._ingest_attachments(recipient, uid_hash, parsed["attachments"], pending)
                body = self._creator_body(recipient, uid_hash, parsed["body"], saved_atts, pending)
                if not still_current() or not cfg.email_channel_enabled or not self.is_creator_address(sender_addr):
                    raise RuntimeError("Mailbox settings changed during attachment processing. Retry on next poll.")
                header_line = f"[Email from {parsed['from_raw']}] Subject: {parsed['subject']}"
                if parsed["omissions"]:
                    warnings.extend(parsed["omissions"])
                    header_line += "\n[Incomplete email. " + " ".join(parsed["omissions"]) + "]"
                body_wrapped = wrap_untrusted_external(f"email:{sender_addr}", body)
                full_text = header_line + "\n" + body_wrapped
                if doc_notes:
                    full_text += "\n\n" + "\n\n".join(doc_notes)
                # Commit dedup markers with the durable creator message and wake request.
                delivered = self.world.handle_creator_input(
                    full_text,
                    being_id=recipient,
                    channel="email",
                    attachments=saved_atts,
                    pending_downloads=pending,
                    wake_async=wake_async,
                    skip_wake=defer_wake,
                    email_seen_keys=keys,
                    delivery_current=lambda: (still_current() and cfg.email_channel_enabled
                                              and self.is_creator_address(sender_addr)),
                )
                if delivered.get("skipped") == "configuration_changed":
                    route_changed = True
                    break
                if not delivered.get("ok"):
                    raise RuntimeError("Email was not stored, keeping inbox cursor for retry.")
                if not delivered.get("duplicate"):
                    creator_delivered += 1
                continue

            # Recheck after fetching: a second process may already have
            # committed this message. Reserve the rate limit, signal and
            # mailbox checkpoints in a single transaction.
            with self.world.store.tx():
                if any(self.world.store.kv_get(key, False) for key in keys):
                    for key in keys:
                        self.world.store.kv_set(key, True)
                    continue
                if (not still_current() or is_creator_sender != bool(
                        parsed.get("single_sender") and self.is_creator_address(sender_addr))
                        or (is_creator_sender and cfg.email_channel_enabled)):
                    route_changed = True
                    break
                if cfg.email_triage_enabled and not is_creator_sender:
                    triage = classify_email_triage(parsed["subject"], parsed["from_raw"], parsed["body"])
                    if triage["severity"] in ("urgent", "normal"):
                        raw_bits = [f"From: {parsed['from_raw']}", f"Subject: {parsed['subject']}"]
                        if triage.get("amounts"):
                            raw_bits.append(f"Amounts: {', '.join(triage['amounts'])}")
                        raw_bits.append(f"Triage: {triage['reason']}")
                        if parsed["body"]:
                            raw_bits.append(parsed["body"][:280])
                        wrapped_summary = wrap_untrusted_external(
                            f"email_triage:{sender_addr or 'unknown'}",
                            "\n".join(raw_bits),
                        )
                        allow_urgent_wake = True
                        effective_severity = triage["severity"]
                        if triage["severity"] == "urgent" and not self._allow_triage_urgent_wake(sender_addr):
                            allow_urgent_wake = False
                            effective_severity = "normal"
                        # The shared mailbox has one triage destination, independent
                        # of which poller wins. The oldest enabled monitor owns it.
                        owner = self.world.monitors.triage_owner() if parsed.get("single_sender") else "primary"
                        sig = self.world.monitors.record_signal(
                            being_id=owner,
                            category=triage["category"],
                            severity=effective_severity,
                            title=f"Email ({triage['category']}): {parsed['subject'][:120]}",
                            summary=wrapped_summary,
                            detail={"message_id": msg_id, "from": parsed["from_raw"], "triage": triage,
                                    "sender_address": sender_addr if parsed.get("single_sender") else "",
                                    "mailbox": source},
                            dedup_key=f"email:{uid_hash}",
                            wake_if_urgent=allow_urgent_wake,
                        )
                        if sig.get("created"):
                            signals_created += 1
                        if sig.get("woke_being"):
                            urgent_wakes += 1
                # Always mark processed mail seen (even when triage is disabled) so it is never re-parsed every tick.
                for key in keys:
                    self.world.store.kv_set(key, True)

        if cursor_update and not route_changed and still_current():
            with self.world.store.tx():
                previous = self.world.store.kv_get(cursor_update["key"], {})
                # A concurrent reader may have advanced the mailbox or observed
                # a new UIDVALIDITY. Only move the cursor we actually read.
                if previous == cursor_update["previous"]:
                    self.world.store.kv_set(cursor_update["key"], {
                        "uidvalidity": cursor_update["uidvalidity"], "last_uid": cursor_update["last_uid"],
                    })

        return {
            "creator_delivered": creator_delivered,
            "signals_created": signals_created,
            "urgent_wakes": urgent_wakes,
            **({"warnings": warnings} if warnings else {}),
            **({"skipped": "configuration_changed"} if route_changed or not still_current() else {}),
        }

    def _smtp_settings(self) -> tuple[str, int, str, str]:
        cfg = self.world.config
        with cfg.locked():
            cfg.refresh()
            host = str(cfg.email_smtp_host or "").strip()
            user = str(cfg.email_username or cfg.email_address or "").strip()
            return host, int(cfg.email_smtp_port or 587), user, str(cfg.email_address or user).strip()

    def smtp_identity(self) -> dict[str, str]:
        # Bind the review to the actual mailbox and endpoint. Never store
        # credentials in an approval, even indirectly via a password digest.
        settings = self._smtp_settings()
        return {"from": settings[3], "smtp_account": hashlib.sha256(repr(settings).encode()).hexdigest()}

    def send_approved_email(
        self, *, to_addr: str, subject: str, body: str, expected_account: str | None = None,
    ) -> dict[str, Any]:
        """Send an email via SMTP ONLY after explicit creator approval."""
        cfg = self.world.config
        with cfg.locked():
            settings = self._smtp_settings()
            host, port, user, from_addr = settings
            if expected_account is not None and expected_account != hashlib.sha256(repr(settings).encode()).hexdigest():
                raise RuntimeError("Sender account changed or unverified. Please request a new approval.")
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
        tls_ctx = ssl.create_default_context()
        smtp = None
        sending = False
        try:
            smtp = (smtplib.SMTP_SSL(host, port, context=tls_ctx, timeout=20) if port == 465
                    else smtplib.SMTP(host, port, timeout=20))
            if port != 465:
                smtp.starttls(context=tls_ctx)
            if self._smtp_settings() != settings:
                raise RuntimeError("Sender account changed before login. Please request a new approval.")
            smtp.login(user, pwd)
            if self._smtp_settings() != settings:
                raise RuntimeError("Sender account changed before sending. Please request a new approval.")
            sending = True
            smtp.send_message(msg)
        except (TimeoutError, ConnectionError, smtplib.SMTPServerDisconnected) as exc:
            if sending:
                raise
            raise RuntimeError("SMTP disconnected before sending. No message was submitted.") from exc
        finally:
            if smtp is not None:
                # SMTP.__exit__ can raise on QUIT even after a successful DATA, or
                # mask a lost DATA acknowledgement. Preserve the actual send outcome.
                try:
                    smtp.quit()
                except OSError:
                    log.warning("SMTP session shutdown failed")
                finally:
                    # A non-221 reply does not change successful DATA acceptance.
                    # Explicit close also covers a dropped connection during QUIT.
                    try:
                        smtp.close()
                    except OSError:
                        pass
        return {"ok": True, "to": to_addr.strip(), "subject": msg["Subject"]}
