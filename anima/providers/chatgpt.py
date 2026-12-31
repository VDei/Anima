"""Sign in with ChatGPT (OpenAI OAuth PKCE + Responses API SSE) for Anima.

Allows beings to run on the creator's ChatGPT Plus/Pro/Codex subscription via
`chatgpt:<model>` with automatic browser verification and token refresh.
"""

from __future__ import annotations

import base64
try:
    import fcntl
except ImportError:  # Windows fallback
    fcntl = None  # type: ignore[assignment]
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator

from .. import credentials
from .base import ProviderError, Reply, ToolCall, Usage, safe_json_loads, time_named

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = "https://auth.openai.com/api/accounts/authorize"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
REVOKE_URL = "https://auth.openai.com/api/accounts/oauth/revoke"
JWKS_URL = "https://auth.openai.com/.well-known/jwks.json"
API_URL = "https://api.openai.com/v1"
RESOURCE = "https://api.openai.com/v1"
USAGE_URL = "https://chatgpt.com/settings/usage"

FIRST_CLIENT = "dynamic_agent_client"
AGENT_NAME = "Anima"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = ("openid", "profile", "email", "offline_access", "resource.invoke", PLAN_SCOPE)
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT = 1455
CALLBACK_PATH = "/auth/callback"
USER_AGENT = "Anima/1.0"

# RFC 8017 §9.2 EMSA-PKCS1-v1_5 DER DigestInfo prefix for SHA-256
_SHA256_DER_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
_JWKS_CACHE_TTL = 3600.0
_REVOKE_RETRY_DELAYS = (0.25, 0.75)
_SSE_MAX_BYTES = 4 * 1024 * 1024      # Normal Responses replies are 28-162 KB; runaway streams reached ~13 MB.
_SSE_MAX_LINE_BYTES = 2 * 1024 * 1024 # Cap single SSE line before parsing to prevent unbounded buffering.
_SSE_READ_CHUNK_BYTES = 16 * 1024
_SSE_MAX_NO_PROGRESS_S = 90.0         # Abort streams that send keepalives/meta frames without content progress.
log = logging.getLogger("anima.chatgpt")
_SECRET_VALUE_RE = re.compile(
    r"(?i)(\b(?:access_token|refresh_token|id_token|client_secret|authorization|code_verifier)\b\s*[:=]\s*['\"]?)([^'\"\s&,;}]+)"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]+=*")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}\b")


def _redact_text(raw: Any, *, max_len: int = 240) -> str:
    """Scrub tokens/credentials from OAuth and Responses API error text before logging or display."""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _JWT_RE.sub("[REDACTED_JWT]", text)
    text = _SECRET_VALUE_RE.sub(lambda m: f"{m.group(1)}[REDACTED]", text)
    return text[:max_len]


def _safe_oauth_error_code(data: dict[str, Any], *, fallback: str = "oauth_error") -> str:
    raw = str(data.get("error") or "").strip()
    if raw and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", raw):
        return raw
    return fallback


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _decode_jwt_payload(jwt_str: str) -> dict[str, Any]:
    parts = jwt_str.split(".")
    if len(parts) < 2:
        return {}
    try:
        data = json.loads(_b64url_decode(parts[1]).decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _verify_rs256_signature(signing_input: bytes, signature: bytes, *, n_b64: str, e_b64: str) -> bool:
    """Verify an RS256 (RSASSA-PKCS1-v1_5 + SHA-256) JWT signature in pure Python stdlib."""
    try:
        n = int.from_bytes(_b64url_decode(n_b64), "big")
        e = int.from_bytes(_b64url_decode(e_b64), "big")
    except Exception:
        return False
    if n <= 0 or e < 3 or (e & 1) == 0 or e >= n or n.bit_length() < 1024:
        return False
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s <= 0 or s >= n:
        return False
    t = _SHA256_DER_PREFIX + hashlib.sha256(signing_input).digest()
    ps_len = k - len(t) - 3
    if ps_len < 8:
        return False
    expected = b"\x00\x01" + (b"\xff" * ps_len) + b"\x00" + t
    em = pow(s, e, n).to_bytes(k, "big")
    return hmac.compare_digest(em, expected)


def _verify_id_token(
    id_token: str,
    *,
    jwks: list[dict[str, Any]],
    expected_issuer: str,
    expected_audience: str,
    expected_nonce: str | None,
    now: float | None = None,
    leeway: float = 60.0,
) -> dict[str, Any]:
    """Cryptographically verify an OIDC ID token (RS256 via JWKS) and validate iss/aud/exp/nbf/nonce."""
    if not id_token or id_token.count(".") != 2:
        raise ProviderError("Missing or malformed ID token.")
    header_b64, payload_b64, sig_b64 = id_token.split(".")
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        signature = _b64url_decode(sig_b64)
    except Exception:
        raise ProviderError("Failed to decode ID token segments.") from None
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise ProviderError("Invalid ID token JSON structure.")
    if header.get("alg") != "RS256":
        raise ProviderError(f"Unsupported ID token alg '{header.get('alg')}' (expected RS256).")

    kid = header.get("kid")
    candidates: list[dict[str, Any]] = []
    for key in jwks:
        if not isinstance(key, dict) or key.get("kty") != "RSA":
            continue
        if key.get("use") and key.get("use") != "sig":
            continue
        if key.get("alg") and key.get("alg") != "RS256":
            continue
        if kid and key.get("kid") and key.get("kid") != kid:
            continue
        if key.get("n") and key.get("e"):
            candidates.append(key)

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    if not any(_verify_rs256_signature(signing_input, signature, n_b64=str(k["n"]), e_b64=str(k["e"])) for k in candidates):
        raise ProviderError("ID token signature verification failed against JWKS.")

    # Standard OIDC claim validation
    iss = str(payload.get("iss") or "").rstrip("/")
    if iss != expected_issuer.rstrip("/"):
        raise ProviderError(f"ID token issuer mismatch: got '{iss}', expected '{expected_issuer}'.")

    aud = payload.get("aud")
    if isinstance(aud, str):
        aud_ok = hmac.compare_digest(aud, expected_audience)
    elif isinstance(aud, list):
        aud_ok = expected_audience in aud
        if aud_ok and len(aud) > 1:
            azp = str(payload.get("azp") or "")
            aud_ok = hmac.compare_digest(azp, expected_audience)
    else:
        aud_ok = False
    if not aud_ok:
        raise ProviderError("ID token audience (aud) does not match issued client_id.")

    now_ts = time.time() if now is None else float(now)
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or now_ts >= float(exp) + leeway:
        raise ProviderError("ID token is expired or missing exp claim.")
    nbf = payload.get("nbf")
    if nbf is not None:
        if not isinstance(nbf, (int, float)) or now_ts + leeway < float(nbf):
            raise ProviderError("ID token is not yet valid (nbf).")
    iat = payload.get("iat")
    if iat is not None and (not isinstance(iat, (int, float)) or float(iat) > now_ts + 300.0):
        raise ProviderError("ID token issued-at (iat) is in the future.")

    if expected_nonce is not None:
        tok_nonce = payload.get("nonce")
        if not isinstance(tok_nonce, str) or not tok_nonce or not hmac.compare_digest(tok_nonce, expected_nonce):
            raise ProviderError("ID token nonce mismatch.")

    return payload


def _extract_granted_scopes(token_data: dict[str, Any], callback_params: dict[str, Any] | None = None) -> set[str]:
    """Extract granted OAuth scopes from token response, JWT access token claims, or callback."""
    raw = str(token_data.get("scope") or "").strip()
    if raw:
        return set(raw.split())
    at_claims = _decode_jwt_payload(str(token_data.get("access_token") or ""))
    scp = at_claims.get("scp") or at_claims.get("scope")
    if isinstance(scp, list):
        return {str(s).strip() for s in scp if str(s).strip()}
    if isinstance(scp, str) and scp.strip():
        return set(scp.strip().split())
    if callback_params and callback_params.get("scope"):
        return set(str(callback_params["scope"]).split())
    return set()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so OAuth codes and Bearer tokens never leak across hosts."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Blocked HTTP {code} redirect to protect ChatGPT OAuth credentials",
            headers,
            fp,
        )


def _http_opener(url: str) -> urllib.request.OpenerDirector:
    handlers: list[Any] = [_NoRedirectHandler()]
    if "127.0.0.1" in url or "localhost" in url:
        handlers.append(urllib.request.ProxyHandler({}))
    if url.startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    return urllib.request.build_opener(*handlers)


def _form_post(url: str, form: dict[str, str], *, timeout: float = 20.0) -> tuple[int, dict[str, Any]]:
    body = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    opener = _http_opener(url)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(1_000_000)
            if not raw.strip():
                return resp.status, {}
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                return resp.status, parsed if isinstance(parsed, dict) else {"value": parsed}
            except json.JSONDecodeError:
                return resp.status, {}
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read(65536)
        except Exception:
            pass
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            data = {"error": raw.decode("utf-8", errors="replace") or str(exc.reason)}
        return exc.code, data if isinstance(data, dict) else {"error": str(data)}
    except Exception as exc:
        raise ProviderError(f"ChatGPT OAuth network error ({url}): {_redact_text(exc)}", retryable=True, unreachable=True) from None


class ChatGPTAuth:
    """Manages Sign in with ChatGPT OAuth sessions for an Anima home."""

    def __init__(
        self,
        home: Path,
        *,
        issuer: str = ISSUER,
        authorize_url: str = AUTHORIZE_URL,
        token_url: str = TOKEN_URL,
        revoke_url: str = REVOKE_URL,
        jwks_url: str = JWKS_URL,
        api_url: str = API_URL,
    ) -> None:
        self.home = Path(home)
        self.auth_path = self.home / "chatgpt_auth.json"
        self.lock_path = self.home / ".chatgpt_auth.lock"
        self.issuer = issuer.rstrip("/")
        self.authorize_url = authorize_url
        self.token_url = token_url
        self.revoke_url = revoke_url
        self.jwks_url = jwks_url
        self.api_url = api_url.rstrip("/")
        self._lock = threading.RLock()
        self._pending_lock = threading.Lock()
        self._pending_status: dict[str, Any] = {"state": "idle"}
        self._pending_redirect: tuple[str, Callable[[str], bool]] | None = None
        self._auth_generation = 0
        self._active_cancel: threading.Event | None = None
        self._jwks_cache: tuple[float, list[dict[str, Any]]] | None = None

    @contextmanager
    def _state_lock(self) -> Iterator[None]:
        """Serialize credential access across both threads and processes (CLI vs Web UI)."""
        with self._lock:
            if fcntl is None:
                yield
                return
            self.home.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                try:
                    os.chmod(str(self.lock_path), 0o600)
                except OSError:
                    pass
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _fetch_jwks(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force_refresh and self._jwks_cache is not None and now - self._jwks_cache[0] < _JWKS_CACHE_TTL:
            return self._jwks_cache[1]
        req = urllib.request.Request(
            self.jwks_url,
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            method="GET",
        )
        opener = _http_opener(self.jwks_url)
        try:
            with opener.open(req, timeout=15.0) as resp:
                data = json.loads(resp.read(1_000_000).decode("utf-8", errors="replace"))
        except Exception as exc:
            raise ProviderError(f"Failed to fetch JWKS ({self.jwks_url}): {exc}", retryable=True) from None
        keys = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(keys, list) or not keys:
            raise ProviderError("JWKS response contained no signing keys.")
        self._jwks_cache = (now, keys)
        return keys

    def _verify_id_token_with_jwks(
        self,
        id_token: str,
        *,
        expected_audience: str,
        expected_nonce: str | None,
    ) -> dict[str, Any]:
        jwks = self._fetch_jwks(force_refresh=False)
        try:
            return _verify_id_token(
                id_token,
                jwks=jwks,
                expected_issuer=self.issuer,
                expected_audience=expected_audience,
                expected_nonce=expected_nonce,
            )
        except ProviderError as exc:
            if "signature verification failed" not in str(exc).lower():
                raise
            # Retry once with fresh JWKS in case OpenAI rotated signing keys
            fresh_jwks = self._fetch_jwks(force_refresh=True)
            return _verify_id_token(
                id_token,
                jwks=fresh_jwks,
                expected_issuer=self.issuer,
                expected_audience=expected_audience,
                expected_nonce=expected_nonce,
            )

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError()
        except FileNotFoundError:
            return {}
        except (ValueError, OSError):
            raise credentials.StorageError("Unable to read ChatGPT sign-in data. Check the file and its permissions.") from None
        return credentials.unseal(self.auth_path, data)

    def _save(self, data: dict[str, Any]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        credentials.write_document(self.auth_path, data)

    @staticmethod
    def _strip_tokens(rec: dict[str, Any], *, bump_epoch: bool = False) -> dict[str, Any]:
        cleaned: dict[str, Any] = {}
        for key in ("host_id", "client_id", "last_revoke_warning"):
            val = rec.get(key)
            if val and not (key == "client_id" and val == FIRST_CLIENT):
                cleaned[key] = val
        epoch = int(rec.get("auth_epoch") or 0)
        cleaned["auth_epoch"] = epoch + 1 if bump_epoch else epoch
        return cleaned

    def _record_revoke_warning(self, message: str) -> None:
        safe = _redact_text(message, max_len=300)
        if not safe:
            return
        with self._state_lock():
            cur = self._load()
            cur["last_revoke_warning"] = safe
            self._save(cur)

    def _clear_revoke_warning_if_epoch(self, expected_epoch: int) -> None:
        with self._state_lock():
            cur = self._load()
            if int(cur.get("auth_epoch") or 0) == expected_epoch and cur.get("last_revoke_warning"):
                cur.pop("last_revoke_warning", None)
                self._save(cur)

    def _cancel_pending(self) -> None:
        with self._pending_lock:
            self._auth_generation += 1
            if self._active_cancel is not None:
                self._active_cancel.set()
                self._active_cancel = None
            self._pending_status = {"state": "idle"}
            self._pending_redirect = None

    def _revoke_remote(self, token: str, client_id: str, *, token_type_hint: str = "refresh_token") -> tuple[bool, str]:
        if not token:
            return True, ""
        if not client_id or client_id == FIRST_CLIENT:
            return False, "Missing issued client_id for revocation."
        revoke_error = ""
        attempts = 1 + len(_REVOKE_RETRY_DELAYS)
        for idx in range(attempts):
            try:
                status, data = _form_post(
                    self.revoke_url,
                    {"token": token, "token_type_hint": token_type_hint, "client_id": client_id},
                    timeout=8.0,
                )
                if status == 200:
                    return True, ""
                code = _safe_oauth_error_code(data, fallback="revoke_failed")
                revoke_error = f"HTTP {status} ({code})"
                if status < 500:
                    break
            except ProviderError as exc:
                revoke_error = _redact_text(exc)
            if idx < len(_REVOKE_RETRY_DELAYS):
                time.sleep(_REVOKE_RETRY_DELAYS[idx])
        return False, revoke_error

    def status(self) -> dict[str, Any]:
        # Status must remain usable while another process refreshes the tokens,
        # and a locked keychain must not take the entire settings page down.
        try:
            rec = self._load()
        except credentials.StorageError as exc:
            rec = {"last_revoke_warning": str(exc)}
        raw_scope = str(rec.get("scope") or "").strip()
        scopes = sorted(set(raw_scope.split())) if raw_scope else []
        has_tokens = bool(rec.get("access_token") and rec.get("refresh_token"))
        # Preserve backwards compatibility with existing records that predate persisted scope.
        plan_enabled = (PLAN_SCOPE in scopes) if scopes else bool(rec.get("plan_usage_enabled", has_tokens))
        signed_in = bool(rec.get("subject") and (has_tokens or rec.get("plan_usage_enabled") is False))
        connected = bool(has_tokens and plan_enabled)
        with self._pending_lock:
            pending = dict(self._pending_status)
        return {
            "connected": connected,
            "signed_in": signed_in,
            "plan_usage_enabled": plan_enabled if (has_tokens or signed_in) else False,
            "scopes": scopes,
            "email": rec.get("email") or "",
            "auth_epoch": int(rec.get("auth_epoch") or 0),  # another one after each sign-in
            "usage_url": USAGE_URL,
            "last_revoke_warning": str(rec.get("last_revoke_warning") or ""),
            "pending": pending,
        }

    def disconnect(self) -> dict[str, Any]:
        # Cancel any in-flight OAuth attempt in this process before clearing state.
        self._cancel_pending()
        with self._state_lock():
            rec = self._load()
            rt = str(rec.get("refresh_token") or "").strip()
            at = str(rec.get("access_token") or "").strip()
            cid = str(rec.get("client_id") or "").strip()
            # Keep host_id and valid issued client_id, clear tokens, bump auth_epoch to fence stale attempts.
            cleaned = self._strip_tokens(rec, bump_epoch=True)
            disc_epoch = int(cleaned["auth_epoch"])
            self._save(cleaned)

        if not (rt or at):
            return {"ok": True, "revoked": False, "signed_out": True, "revoke_error": ""}
        token_to_revoke = rt or at
        hint = "refresh_token" if rt else "access_token"
        revoked, revoke_error = self._revoke_remote(token_to_revoke, cid, token_type_hint=hint)
        if revoked:
            self._clear_revoke_warning_if_epoch(disc_epoch)
        else:
            warn = (
                f"Remote revocation was not confirmed ({revoke_error or 'revoke_failed'}). "
                "Check ChatGPT Settings -> Usage."
            )
            self._record_revoke_warning(warn)
        return {"ok": True, "revoked": revoked, "revoke_error": revoke_error}

    def complete_browser_redirect(self, url: str) -> bool:
        """For a browser on another device. Accept only the current loopback redirect."""
        with self._pending_lock:
            pending = self._pending_redirect
        if not pending or not isinstance(url, str) or not url.strip().startswith(pending[0] + "?"):
            return False
        try:
            return pending[1](url)
        except (ValueError, TypeError):
            return False

    def begin_oauth(self, *, open_browser: bool = True, timeout: float = 300.0) -> dict[str, Any]:
        """Start local callback server, build verification URL, and finish sign-in in background."""
        with self._state_lock():
            rec = self._load()
            if not rec.get("host_id"):
                rec["host_id"] = f"urn:uuid:{uuid.uuid4()}"
                self._save(rec)
            saved_cid = str(rec.get("client_id") or "").strip()
            client_id = saved_cid if (saved_cid and saved_cid != FIRST_CLIENT) else FIRST_CLIENT
            host_id = str(rec["host_id"])
            attempt_epoch = int(rec.get("auth_epoch") or 0)
        attempt_id = f"att_{uuid.uuid4().hex}"
        cancel_event = threading.Event()
        attempt_result_lock = threading.Lock()
        attempt_result: dict[str, Any] = {"state": "waiting"}

        verifier, challenge = _pkce_pair()
        state = _b64url(secrets.token_bytes(24))
        nonce = _b64url(secrets.token_bytes(24))
        result_box: dict[str, Any] = {}
        got_callback = threading.Event()

        def record_callback(params: dict[str, str]) -> bool:
            with self._pending_lock:
                if got_callback.is_set() or cancel_event.is_set() or attempt_gen != self._auth_generation or not self._pending_redirect:
                    return False
                result_box["params"] = params
                got_callback.set()
                self._pending_redirect = None
                return True

        class CallbackHandler(BaseHTTPRequestHandler):
            timeout = 2.0  # browsers open connections ahead of time, and one that says nothing would keep out the answer

            def log_message(self, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != CALLBACK_PATH:
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}
                if not hmac.compare_digest(str(qs.get("state") or ""), state):
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Invalid OAuth state.")
                    return
                if not record_callback(qs):
                    self.send_error(409)
                    return
                html = (
                    "<!doctype html><html><body style='font-family:system-ui;padding:40px;text-align:center'>"
                    + ("<h2>Almost done</h2><p>Return to Anima. It shows whether the sign-in has worked. You can close this tab.</p>" if qs.get("code") and not qs.get("error")
                       else "<h2>Not connected</h2><p>Return to Anima to see why. You can close this tab.</p>") +
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)

        class _ReusableHTTPServer(HTTPServer):
            allow_reuse_address = True

        try:
            srv = _ReusableHTTPServer((CALLBACK_HOST, CALLBACK_PORT), CallbackHandler)
        except OSError:
            srv = _ReusableHTTPServer((CALLBACK_HOST, 0), CallbackHandler)
        port = srv.server_address[1]
        redirect_uri = f"http://{CALLBACK_HOST}:{port}{CALLBACK_PATH}"

        def submit_callback_url(raw_url: str) -> bool:
            """Accept a pasted redirect URL (for headless VPS without SSH port forwarding)."""
            with self._pending_lock:
                if cancel_event.is_set() or attempt_gen != self._auth_generation:
                    return False
            cleaned = str(raw_url or "").strip()
            if not cleaned:
                return False
            parsed = urllib.parse.urlparse(cleaned)
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}
            if not qs.get("code") and not qs.get("error"):
                return False
            if not hmac.compare_digest(str(qs.get("state") or ""), state):
                return False
            return record_callback(qs)

        def get_result() -> dict[str, Any]:
            with attempt_result_lock:
                return dict(attempt_result)

        params: dict[str, str] = {
            "client_id": client_id,
            "ext_agent_host_id": host_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(SCOPES),
            "resource": RESOURCE,
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
        if client_id == FIRST_CLIENT:
            params["agent_name_hint"] = AGENT_NAME
        auth_url = self.authorize_url + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)

        with self._pending_lock:
            self._auth_generation += 1
            if self._active_cancel is not None:
                self._active_cancel.set()
            self._active_cancel = cancel_event
            attempt_gen = self._auth_generation
            self._pending_status = {"state": "waiting", "url": auth_url}
            self._pending_redirect = redirect_uri, submit_callback_url

        def _set_attempt_status(payload: dict[str, Any]) -> None:
            with attempt_result_lock:
                attempt_result.clear()
                attempt_result.update(payload)
            with self._pending_lock:
                if attempt_gen == self._auth_generation:
                    self._pending_status = dict(payload)

        def _is_stale(current_rec: dict[str, Any] | None = None) -> bool:
            if cancel_event.is_set():
                return True
            with self._pending_lock:
                if attempt_gen != self._auth_generation:
                    return True
            if current_rec is not None and int(current_rec.get("auth_epoch") or 0) != attempt_epoch:
                return True
            return False

        def cancel() -> None:
            cancel_event.set()
            with self._pending_lock:
                is_current = (attempt_gen == self._auth_generation)
                if is_current:
                    self._auth_generation += 1
                    if self._active_cancel is cancel_event:
                        self._active_cancel = None
                    self._pending_status = {"state": "cancelled", "error": "Sign-in cancelled."}
                    self._pending_redirect = None
            with attempt_result_lock:
                attempt_result.clear()
                attempt_result.update({"state": "cancelled", "error": "Sign-in cancelled."})
            # Only strip/revoke credentials owned by THIS exact attempt_id (never touch a newer session).
            rt_to_revoke = ""
            at_to_revoke = ""
            cid_to_revoke = ""
            with self._state_lock():
                cur = self._load()
                if cur.get("owner_attempt_id") == attempt_id and (
                    cur.get("refresh_token") or cur.get("access_token")
                ):
                    rt_to_revoke = str(cur.get("refresh_token") or "").strip()
                    at_to_revoke = str(cur.get("access_token") or "").strip()
                    cid_to_revoke = str(cur.get("client_id") or "").strip()
                    self._save(self._strip_tokens(cur, bump_epoch=True))
            tok = rt_to_revoke or at_to_revoke
            if tok and cid_to_revoke:
                hint = "refresh_token" if rt_to_revoke else "access_token"
                revoked, rev_err = self._revoke_remote(tok, cid_to_revoke, token_type_hint=hint)
                if not revoked:
                    msg = (
                        f"Sign-in cancelled, but remote revocation was not confirmed ({rev_err or 'revoke_failed'}). "
                        "Check ChatGPT Settings -> Usage."
                    )
                    self._record_revoke_warning(msg)
                    with attempt_result_lock:
                        attempt_result.update({"revoked": False, "revoke_error": rev_err, "error": msg})
                    with self._pending_lock:
                        if self._active_cancel is None and self._pending_status.get("state") == "cancelled":
                            self._pending_status = {"state": "cancelled", "revoked": False, "error": msg}

        def _handle_stale_grant(issued_rt: str, issued_at: str, final_client: str) -> None:
            tok = issued_rt or issued_at
            hint = "refresh_token" if issued_rt else "access_token"
            revoked, rev_err = self._revoke_remote(tok, final_client, token_type_hint=hint)
            msg = (
                "Sign-in cancelled (remote grant revoked)."
                if revoked
                else (
                    f"Sign-in cancelled, but remote revocation was not confirmed ({rev_err or 'revoke_failed'}). "
                    "Check ChatGPT Settings -> Usage."
                )
            )
            if not revoked:
                self._record_revoke_warning(msg)
            _set_attempt_status({"state": "cancelled", "error": msg, "revoked": revoked})

        def _finish() -> None:
            srv.timeout = 1.0
            deadline = time.monotonic() + timeout
            try:
                while not got_callback.is_set() and not cancel_event.is_set() and time.monotonic() < deadline:
                    srv.handle_request()
            finally:
                srv.server_close()
                with self._pending_lock:
                    if attempt_gen == self._auth_generation:
                        self._pending_redirect = None

            if _is_stale():
                _set_attempt_status({"state": "cancelled", "error": "Sign-in cancelled."})
                return

            if not got_callback.is_set():
                _set_attempt_status({"state": "error", "error": "Sign-in timed out. " + (
                    "If the home runs on another computer than your browser, use `anima chatgpt connect --no-browser` there."
                    if open_browser else "Type the command again and use its new link.")})
                return

            cb = result_box.get("params") or {}
            if cb.get("error"):
                _set_attempt_status({"state": "error", "error": _redact_text(cb.get("error_description") or cb["error"])})
                return

            cb_iss = str(cb.get("iss") or "").strip().rstrip("/")
            if cb_iss and cb_iss != self.issuer:
                _set_attempt_status({"state": "error", "error": f"Callback issuer mismatch: '{cb_iss}'."})
                return

            code = str(cb.get("code") or "")
            cb_client = str(cb.get("client_id") or "").strip()
            if client_id == FIRST_CLIENT:
                if not cb_client or cb_client == FIRST_CLIENT:
                    _set_attempt_status({
                        "state": "error",
                        "error": "Authorization callback did not return an issued client_id.",
                    })
                    return
                final_client = cb_client
            else:
                if cb_client == FIRST_CLIENT:
                    _set_attempt_status({
                        "state": "error",
                        "error": "Authorization callback returned invalid placeholder client_id.",
                    })
                    return
                final_client = cb_client or client_id

            if not code:
                _set_attempt_status({"state": "error", "error": "No authorization code returned."})
                return

            try:
                # Re-check persisted auth_epoch under file lock BEFORE calling token exchange.
                with self._state_lock():
                    if _is_stale(self._load()):
                        _set_attempt_status({"state": "cancelled", "error": "Sign-in cancelled."})
                        return

                status, data = _form_post(self.token_url, {
                    "grant_type": "authorization_code",
                    "client_id": final_client,
                    "code": code,
                    "code_verifier": verifier,
                    "redirect_uri": redirect_uri,
                    "resource": RESOURCE,
                })
                if status != 200 or not data.get("access_token"):
                    err = _safe_oauth_error_code(data, fallback="unknown")
                    raise ProviderError(f"Token exchange failed (HTTP {status}): {err}")

                issued_rt = str(data.get("refresh_token") or "").strip()
                issued_at = str(data.get("access_token") or "").strip()

                # If cancelled or superseded while exchanging, revoke ONLY this attempt's grant.
                with self._state_lock():
                    stale_after_exchange = _is_stale(self._load())
                if stale_after_exchange:
                    _handle_stale_grant(issued_rt, issued_at, final_client)
                    return

                id_token = str(data.get("id_token") or "")
                claims = self._verify_id_token_with_jwks(
                    id_token,
                    expected_audience=final_client,
                    expected_nonce=nonce,
                )
                granted_scopes = _extract_granted_scopes(data, cb)
                if PLAN_SCOPE not in granted_scopes:
                    err_msg = (
                        f"ChatGPT sign-in did not grant required scope '{PLAN_SCOPE}'. "
                        "Ensure your account has an active ChatGPT Plus/Pro/Codex plan with direct token usage."
                    )
                    stale_commit = False
                    with self._state_lock():
                        cur = self._load()
                        if _is_stale(cur):
                            stale_commit = True
                        else:
                            self._save({
                                "host_id": host_id,
                                "client_id": final_client,
                                "owner_attempt_id": attempt_id,
                                "subject": str(claims.get("sub") or ""),
                                "email": str(claims.get("email") or ""),
                                "scope": " ".join(sorted(granted_scopes)),
                                "plan_usage_enabled": False,
                                "auth_epoch": int(cur.get("auth_epoch") or 0) + 1,
                                "last_revoke_warning": str(cur.get("last_revoke_warning") or ""),
                            })
                    if stale_commit:
                        _handle_stale_grant(issued_rt, issued_at, final_client)
                        return
                    _set_attempt_status({
                        "state": "plan_usage_disabled",
                        "email": str(claims.get("email") or ""),
                        "error": err_msg,
                    })
                    return

                expires_in = float(data.get("expires_in") or 3600)
                stale_commit = False
                with self._state_lock():
                    cur = self._load()
                    if _is_stale(cur):
                        stale_commit = True
                    else:
                        new_rec = {
                            "host_id": host_id,
                            "client_id": final_client,
                            "owner_attempt_id": attempt_id,
                            "access_token": issued_at,
                            "refresh_token": issued_rt or str(cur.get("refresh_token") or ""),
                            "expires_at": time.time() + min(expires_in, 86400.0),
                            "email": str(claims.get("email") or ""),
                            "subject": str(claims.get("sub") or ""),
                            "scope": " ".join(sorted(granted_scopes)),
                            "plan_usage_enabled": True,
                            "auth_epoch": int(cur.get("auth_epoch") or 0) + 1,
                            "last_revoke_warning": str(cur.get("last_revoke_warning") or ""),
                        }
                        self._save(new_rec)
                        if _is_stale():
                            latest = self._load()
                            if latest.get("owner_attempt_id") == attempt_id:
                                self._save(self._strip_tokens(latest, bump_epoch=True))
                            stale_commit = True
                if stale_commit:
                    _handle_stale_grant(issued_rt, issued_at, final_client)
                    return
                _set_attempt_status({"state": "connected", "email": str(claims.get("email") or "")})
            except Exception as exc:
                _set_attempt_status({"state": "error", "error": _redact_text(exc)})

        thread = threading.Thread(target=_finish, name="anima-chatgpt-oauth", daemon=True)
        thread.start()
        if open_browser:
            webbrowser.open(auth_url)
        return {
            "url": auth_url,
            "redirect_uri": redirect_uri,
            "thread": thread,
            "submit_callback_url": submit_callback_url,
            "cancel": cancel,
            "get_result": get_result,
        }

    def get_access_token(self, *, force_refresh: bool = False, failed_token: str | None = None) -> str:
        try:
            return self._access_token(force_refresh, failed_token)
        except credentials.StorageError:
            # An unavailable sign-in must not prevent the router trying the next model.
            # Ordinary write errors still alert callers before a token is rotated.
            raise ProviderError("Cannot access ChatGPT sign-in data. Check the credential store.", status=401) from None

    def _access_token(self, force_refresh: bool, failed_token: str | None) -> str:
        with self._state_lock():
            rec = self._load()
            token = str(rec.get("access_token") or "")
            refresh = str(rec.get("refresh_token") or "")
            client_id = str(rec.get("client_id") or "").strip()
            expires_at = float(rec.get("expires_at") or 0.0)
            if not token:
                raise ProviderError("ChatGPT subscription is not connected. Connect it on the page of the home, under Model, or run `anima chatgpt connect`.",
                                    status=401)
            now_ts = time.time()
            # Avoid duplicate refresh when another thread/process already rotated past failed_token.
            if failed_token and token != failed_token and now_ts < expires_at - 180.0:
                return token
            if not force_refresh and now_ts < expires_at - 180.0:
                return token
            if not refresh or not client_id or client_id == FIRST_CLIENT:
                if force_refresh or now_ts >= expires_at:
                    raise ProviderError(
                        "ChatGPT access token expired and cannot be refreshed (missing refresh_token or issued client_id). "
                        "Please reconnect ChatGPT subscription.",
                        status=401,
                    )
                return token

            self._save(rec)  # the server takes a refresh token only once, so its successor must find room
            status, data = _form_post(self.token_url, {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh,
                "resource": RESOURCE,
            })
            if status != 200 or not data.get("access_token"):
                err_code = str(data.get("error") or "").strip().lower()
                if status in (400, 401) and err_code in ("invalid_grant", "invalid_client", "unauthorized_client"):
                    cleaned = self._strip_tokens(rec, bump_epoch=True)
                    if err_code == "invalid_client":
                        cleaned.pop("client_id", None)
                    self._save(cleaned)
                raise ProviderError(
                    f"ChatGPT token refresh failed (HTTP {status}: {err_code or 'error'}). Please reconnect ChatGPT subscription.",
                    retryable=status in (429, 500, 502, 503, 504),
                    status=status, unreachable=True,
                )

            scopes = _extract_granted_scopes(data) if data.get("scope") else None
            if data.get("refresh_token"):
                rec["refresh_token"] = str(data["refresh_token"])
            if scopes is not None:
                rec["scope"] = " ".join(sorted(scopes))
            self._save(rec)  # before anything below can fail, or the next attempt would send the used token
            if scopes is not None and PLAN_SCOPE not in scopes:
                raise ProviderError(
                    f"Refreshed ChatGPT token is missing required scope '{PLAN_SCOPE}'. Please reconnect ChatGPT subscription.",
                    status=403,
                )
            if data.get("id_token"):
                claims = self._verify_id_token_with_jwks(
                    str(data["id_token"]),
                    expected_audience=client_id,
                    expected_nonce=None,
                )
                if claims.get("email"):
                    rec["email"] = str(claims["email"])
                if claims.get("sub"):
                    rec["subject"] = str(claims["sub"])

            rec["access_token"] = str(data["access_token"])
            rec["expires_at"] = time.time() + min(float(data.get("expires_in") or 3600), 86400.0)
            self._save(rec)
            return rec["access_token"]

    def list_models(self, *, timeout: float = 10.0) -> list[dict[str, Any]]:
        url = f"{self.api_url}/models"
        opener = _http_opener(url)
        data: dict[str, Any] | None = None
        failed_token: str | None = None
        for attempt in (0, 1):
            token = self.get_access_token(force_refresh=(attempt == 1), failed_token=failed_token)
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": USER_AGENT},
                method="GET",
            )
            try:
                with opener.open(req, timeout=timeout) as resp:
                    data = json.loads(resp.read(1_000_000).decode("utf-8", errors="replace"))
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 0:
                    failed_token = token
                    continue
                raise ProviderError(f"Failed to list ChatGPT models (HTTP {exc.code}): {_redact_text(exc.reason)}", retryable=exc.code in (429, 500, 502, 503, 504), status=exc.code) from None
            except Exception as exc:
                raise ProviderError(f"Failed to list ChatGPT models: {_redact_text(exc)}", retryable=True) from None

        if not isinstance(data, dict):
            return []
        rows = data.get("data") or data.get("models") or []
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("slug") or row.get("id") or "").strip()
            if not mid:
                continue
            out.append({
                "id": mid,
                "context_length": row.get("context_window") or row.get("context_length"),
            })
        return out


def _to_responses_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        if role == "assistant":
            if msg.get("text"):
                items.append({
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": str(msg["text"])}],
                })
            for tc in msg.get("tool_calls") or []:
                items.append({
                    "type": "function_call",
                    "call_id": str(tc["id"]),
                    "name": str(tc["name"]),
                    "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                })
        elif role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": str(msg.get("tool_call_id") or ""),
                "output": str(msg.get("content") or ""),
            })
        else:
            content_u: list[dict[str, Any]] = []
            text_val = str(msg.get("text") or msg.get("content") or "")
            if text_val:
                content_u.append({"type": "input_text", "text": text_val})
            for img in msg.get("images") or []:
                b64 = img.get("data_b64") or ""
                mime = img.get("mime_type") or "image/jpeg"
                if b64:
                    content_u.append({"type": "input_image", "image_url": f"data:{mime};base64,{b64}"})
            items.append({"type": "message", "role": "user", "content": content_u or [{"type": "input_text", "text": ""}]})
    return items


class ApiKey:
    """In place of the sign-in, where a key of the OpenAI API pays for the request."""

    def __init__(self, api_url: str, key: str) -> None:
        self.api_url, self.key = api_url.rstrip("/"), key

    def get_access_token(self, **_: Any) -> str:
        return self.key


def needs_responses(base_url: str, model: str) -> bool:
    """Starting with GPT-5.4, OpenAI takes tools together with thinking at this interface only, and no longer as Chat Completions."""
    version = re.match(r"gpt-(\d+(?:\.\d+)?)", model.lower())
    return bool(version) and float(version[1]) >= 5.4 and (urllib.parse.urlsplit(base_url).hostname or "").endswith("api.openai.com")


def complete_chatgpt(
    auth: ChatGPTAuth | ApiKey,
    *,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    reasoning_effort: str = "",
    timeout: float = 180.0,
    max_tokens: int | None = None,
    extra_body: dict[str, Any] | None = None,
) -> Reply:
    """Call OpenAI Responses API (/v1/responses, SSE stream) with the ChatGPT subscription token, which knows no `max_tokens`, or with a key."""
    account = "OpenAI" if isinstance(auth, ApiKey) else "ChatGPT plan"
    payload: dict[str, Any] = {
        "model": model,
        "instructions": system or "You are a helpful autonomous being.",
        "input": _to_responses_input(messages),
        "store": False,
        "stream": True,
    }
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}
    if tools:
        payload["tools"] = [
            {
                "type": "function",
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                "strict": False,  # without this word every argument would become a required one
            }
            for t in tools
        ]
    if max_tokens:
        payload["max_output_tokens"] = max_tokens
    payload.update(extra_body or {})

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = f"{auth.api_url}/responses"
    opener = _http_opener(url)

    failed_token: str | None = None
    for attempt in (0, 1):
        token = auth.get_access_token(force_refresh=(attempt == 1), failed_token=failed_token)
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        try:
            req_started = time.monotonic()
            with _open_stream(opener, req, timeout) as resp:
                rem_total = max(1.0, float(timeout) - (time.monotonic() - req_started))
                effort = str(reasoning_effort or "").strip().lower()
                is_reasoning_model = bool(effort) or bool(re.match(r"^(?:gpt-5|o[1-9])", str(model or "").strip().lower()))
                if effort in ("high", "xhigh"):
                    no_prog = min(rem_total, max(_SSE_MAX_NO_PROGRESS_S, min(rem_total, 240.0)))
                elif is_reasoning_model:
                    no_prog = min(rem_total, max(_SSE_MAX_NO_PROGRESS_S, min(rem_total, 180.0)))
                else:
                    no_prog = min(rem_total, _SSE_MAX_NO_PROGRESS_S)
                return _read_sse_response(
                    resp,
                    max_stream_bytes=_SSE_MAX_BYTES,
                    max_no_progress_s=no_prog,
                    max_total_s=rem_total,
                )
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                failed_token = token
                continue
            err_text = ""
            try:
                err_text = exc.read(4096).decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            retryable = exc.code in (408, 429, 500, 502, 503, 504)
            after = str((exc.headers or {}).get("Retry-After") or "").strip()
            raise ProviderError(
                f"{account} error HTTP {exc.code}: {_redact_text(err_text or exc.reason)}",
                retryable=retryable,
                status=exc.code,
                retry_after=float(after) if after.isdecimal() else time_named(err_text),
            ) from None
        except ProviderError:
            raise
        except Exception as exc:
            reason = getattr(exc, "reason", None)  # of a URLError: the request has not arrived, or not as a whole
            hung_up = isinstance(reason, (BrokenPipeError, ConnectionResetError))
            raise ProviderError(f"{account} request failed: {_redact_text(exc)}", retryable=True,
                                unreachable=reason is not None and not hung_up,
                                status=413 if hung_up else 408 if isinstance(exc, TimeoutError) else None) from None

    raise ProviderError("ChatGPT authentication failed after refresh.", status=401)


def _open_stream(opener: Any, req: urllib.request.Request, timeout: float) -> Any:
    """A timeout waiting for the response must enter the same cooldown as a stalled stream."""
    try:
        return opener.open(req, timeout=timeout)
    except (TimeoutError, urllib.error.URLError) as exc:
        # HTTPError is a URLError too. Pass authentication and quota errors
        # through intact so the caller can refresh the token or report them.
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code != 408:
                raise
            exc.close()
        elif not isinstance(getattr(exc, "reason", exc), TimeoutError):
            raise
        raise ProviderError("Responses request timed out", status=408, retryable=False) from None


def _get_resp_socket(resp: Any) -> Any:
    """Best-effort lookup of the underlying blocking socket for real per-read deadlines."""
    seen: set[int] = set()
    cur: Any = resp
    for _ in range(6):
        if cur is None or id(cur) in seen:
            return None
        seen.add(id(cur))
        if callable(getattr(cur, "settimeout", None)):
            return cur
        nxt = None
        for attr in ("_sock", "sock", "raw", "fp", "_connection"):
            cand = getattr(cur, attr, None)
            if cand is not None:
                nxt = cand
                break
        if nxt is None:
            return None
        cur = nxt
    return None


_SSE_DELTAS = {
    "response.output_text.delta": "text",
    "response.reasoning_text.delta": "reasoning",
    "response.reasoning_summary_text.delta": "reasoning",
    "response.refusal.delta": "refusal",
    "response.function_call_arguments.delta": "arguments",
}
_SSE_EVENTS = frozenset(_SSE_DELTAS) | {
    "response.created", "response.in_progress", "response.output_item.added", "response.output_item.done",
    "response.completed", "response.incomplete", "response.failed", "error",
}


class SSETelemetry:
    """Content-free SSE stream telemetry (counts, char totals, hash-only repetition stats).

    Never stores or logs prompt text, reasoning text, or model output content.
    """

    def __init__(self) -> None:
        self.frames = 0
        self.event_counts: dict[str, int] = {}
        self.delta_chars: dict[str, int] = {}
        self._seen_hashes: set[bytes] = set()
        self.unique_deltas = 0
        self.repeat_deltas = 0
        self._last_hash: bytes | None = None
        self._consec_repeat = 0
        self.max_consec_repeat = 0

    def record_event(self, event_name: str) -> None:
        self.frames += 1
        # Both event names and payloads originate outside this process.
        key = event_name if event_name in _SSE_EVENTS else "other"
        self.event_counts[key] = self.event_counts.get(key, 0) + 1

    def record_delta(self, kind: str, value: str) -> None:
        text = str(value or "")
        k = kind if kind in _SSE_DELTAS.values() else "other"
        self.delta_chars[k] = self.delta_chars.get(k, 0) + len(text)
        digest = hashlib.blake2b(text.encode("utf-8", errors="replace"), digest_size=8).digest()
        if digest == self._last_hash:
            self._consec_repeat += 1
        else:
            self._last_hash = digest
            self._consec_repeat = 1
        if self._consec_repeat > self.max_consec_repeat:
            self.max_consec_repeat = self._consec_repeat
        if digest in self._seen_hashes:
            self.repeat_deltas += 1
        else:
            self.unique_deltas += 1
            self._seen_hashes.add(digest)

    def snapshot(self) -> dict[str, Any]:
        return {
            "frames": self.frames,
            "event_counts": dict(self.event_counts),
            "delta_chars": dict(self.delta_chars),
            "unique_deltas": self.unique_deltas,
            "repeat_deltas": self.repeat_deltas,
            "max_consec_repeat": self.max_consec_repeat,
        }


def _read_sse_response(
    resp: Any,
    *,
    max_stream_bytes: int = _SSE_MAX_BYTES,
    max_line_bytes: int = _SSE_MAX_LINE_BYTES,
    max_no_progress_s: float = _SSE_MAX_NO_PROGRESS_S,
    max_total_s: float = 300.0,
    clock: Any = None,
) -> Reply:
    now_mono = clock or time.monotonic
    started_mono = now_mono()
    last_progress_mono = started_mono
    telemetry = SSETelemetry() if log.isEnabledFor(logging.DEBUG) else None
    bytes_read = 0
    completed: dict[str, Any] | None = None
    incomplete_reason = ""
    delta_text: list[str] = []
    delta_thinking: list[str] = []
    delta_refusal: list[str] = []
    done_tool_calls: list[ToolCall] = []
    event_name = ""
    data_lines: list[str] = []
    sock = _get_resp_socket(resp)
    # Duplicate the underlying OS socket into a plain socket owned by the watchdog so shutdown()
    # never mutates SSLSocket._sslobj across threads or races with resp.close().
    wd_sock: socket.socket | None = None
    if sock is not None and isinstance(sock, socket.socket):
        try:
            dup_fd = os.dup(sock.fileno())
            wd_sock = socket.socket(family=sock.family, type=sock.type, proto=sock.proto, fileno=dup_fd)
        except Exception:
            wd_sock = None
    # Local per-stream watchdog enforcing an absolute monotonic deadline independent of socket.settimeout(),
    # so slow HTTP chunk headers/bodies cannot reset the read deadline indefinitely.
    wd_lock = threading.Lock()
    wd_stop = threading.Event()
    wd_done = False
    wd_shutdown_once = False
    wd_abort_reason: str | None = None
    wd_abort_detail = ""
    wd_thread: threading.Thread | None = None
    aborted = False

    def _shutdown_this_socket() -> None:
        nonlocal wd_shutdown_once
        with wd_lock:
            if wd_shutdown_once:
                return
            wd_shutdown_once = True
        if wd_sock is not None:
            try:
                wd_sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            return
        if sock is not None:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except Exception:
                shutdown_fn = getattr(sock, "shutdown", None)
                if callable(shutdown_fn):
                    try:
                        shutdown_fn(socket.SHUT_RDWR)
                    except Exception:
                        pass

    def _check_watchdog_abort() -> None:
        with wd_lock:
            r_code = wd_abort_reason
            r_detail = wd_abort_detail
        if r_code:
            _abort_runaway(r_code, r_detail)

    def _set_progress() -> None:
        nonlocal last_progress_mono
        t_now = now_mono()
        with wd_lock:
            last_progress_mono = t_now

    def _abort_runaway(reason: str, detail: str) -> None:
        nonlocal aborted
        aborted = True
        elapsed_ms = int(max(0.0, (now_mono() - started_mono) * 1000.0))
        log.warning(
            "chatgpt_sse_aborted reason=%s bytes=%d elapsed_ms=%d",
            reason,
            bytes_read,
            elapsed_ms,
        )
        _shutdown_this_socket()
        status = 408 if reason in ("max_stream_duration", "no_stream_progress") else 502
        raise ProviderError(
            f"ChatGPT SSE stream aborted ({reason}: {detail}; bytes={bytes_read}, elapsed_ms={elapsed_ms})",
            retryable=False,
            status=status,
        )

    def _check_deadlines() -> float | None:
        """Enforce wall-clock and no-progress deadlines; return remaining seconds for blocking I/O."""
        _check_watchdog_abort()
        now_t = now_mono()
        with wd_lock:
            lp = last_progress_mono
        rem_total = (max_total_s - (now_t - started_mono)) if max_total_s > 0 else float("inf")
        rem_prog = (max_no_progress_s - (now_t - lp)) if max_no_progress_s > 0 else float("inf")
        if rem_total <= 0:
            _abort_runaway("max_stream_duration", f"exceeded {max_total_s:.0f}s wall-clock")
        if rem_prog <= 0:
            _abort_runaway("no_stream_progress", f"no content progress for {max_no_progress_s:.0f}s")
        rem = min(rem_total, rem_prog)
        return None if rem == float("inf") else rem

    def _timeout_reason() -> tuple[str, str]:
        with wd_lock:
            if wd_abort_reason:
                return wd_abort_reason, wd_abort_detail
            lp = last_progress_mono
        now_t = now_mono()
        rem_total = (max_total_s - (now_t - started_mono)) if max_total_s > 0 else float("inf")
        rem_prog = (max_no_progress_s - (now_t - lp)) if max_no_progress_s > 0 else float("inf")
        if rem_total <= rem_prog and max_total_s > 0:
            return "max_stream_duration", f"exceeded {max_total_s:.0f}s wall-clock"
        return "no_stream_progress", f"no content progress for {max_no_progress_s:.0f}s"

    def _watchdog_loop() -> None:
        nonlocal wd_done, wd_abort_reason, wd_abort_detail
        while True:
            with wd_lock:
                if wd_done:
                    return
                now_t = now_mono()
                rem_total = (max_total_s - (now_t - started_mono)) if max_total_s > 0 else float("inf")
                rem_prog = (max_no_progress_s - (now_t - last_progress_mono)) if max_no_progress_s > 0 else float("inf")
                if rem_total <= 0:
                    wd_abort_reason = "max_stream_duration"
                    wd_abort_detail = f"exceeded {max_total_s:.0f}s wall-clock"
                    wd_done = True
                    break
                if rem_prog <= 0:
                    wd_abort_reason = "no_stream_progress"
                    wd_abort_detail = f"no content progress for {max_no_progress_s:.0f}s"
                    wd_done = True
                    break
                wait_s = min(rem_total, rem_prog)
            if wd_stop.wait(timeout=max(0.01, min(wait_s, 0.25))):
                return
        # Unblock the stuck HTTPResponse.read1() via kernel shutdown on THIS socket only.
        _shutdown_this_socket()

    def _raise_stream_error(err_obj: Any) -> None:
        code = str(err_obj.get("code") or "") if isinstance(err_obj, dict) else ""
        msg = str(err_obj.get("message") or err_obj or "no reason given") if isinstance(err_obj, dict) else str(err_obj)
        low = f"{code} {msg}".lower()
        # "Failed to generate a response" is none, nor is "we've limited access to this content for safety reasons".
        is_limit = code != "server_error" and bool(re.search(r"limit(?!ed\b)|\brate\b|quota", low))
        is_server = "server_error" in low or "overloaded" in low or "unavailable" in low or not err_obj  # it has failed without a word
        status = 400 if code == "invalid_prompt" else 429 if is_limit else 503 if is_server else 400
        raise ProviderError(
            f"ChatGPT stream error {status} ({_redact_text(code, max_len=64) or 'error'}): {_redact_text(msg)}",  # turned_down_before() reads the number
            retryable=status != 400,
            status=status,
            retry_after=time_named(msg),
        )

    def _dispatch() -> bool:
        """Process one complete SSE frame; return True if terminal event reached."""
        nonlocal completed, incomplete_reason, event_name, data_lines
        ev = event_name
        raw_payload = "\n".join(data_lines).strip()
        event_name = ""
        data_lines = []
        if not raw_payload or raw_payload == "[DONE]":
            return False
        try:
            evt = json.loads(raw_payload)
        except json.JSONDecodeError:
            return False
        if not isinstance(evt, dict):
            return False
        etype = str(evt.get("type") or ev)
        if telemetry is not None:
            telemetry.record_event(etype)
            if etype in _SSE_DELTAS and isinstance(evt.get("delta"), str):
                telemetry.record_delta(_SSE_DELTAS[etype], evt["delta"])
        if etype == "response.output_text.delta" and isinstance(evt.get("delta"), str):
            delta_text.append(evt["delta"])
            if evt["delta"]:
                _set_progress()
        elif etype in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta") and isinstance(evt.get("delta"), str):
            delta_thinking.append(evt["delta"])
            if evt["delta"]:
                _set_progress()
        elif etype == "response.refusal.delta" and isinstance(evt.get("delta"), str):
            delta_refusal.append(evt["delta"])
            if evt["delta"]:
                _set_progress()
        elif etype == "response.function_call_arguments.delta" and isinstance(evt.get("delta"), str):
            if evt["delta"]:
                _set_progress()
        elif etype == "response.output_item.done" and isinstance(evt.get("item"), dict):
            item = evt["item"]
            itype = item.get("type")
            if itype == "function_call":
                name = str(item.get("name") or "").strip()
                if name:
                    done_tool_calls.append(ToolCall(
                        id=str(item.get("call_id") or f"cgpt_{uuid.uuid4().hex[:10]}"),
                        name=name,
                        arguments=safe_json_loads(item.get("arguments")),
                    ))
                    _set_progress()
            elif itype == "reasoning":
                # OpenAI Responses API with store=false emits completed reasoning items with empty
                # summary or encrypted_content and no text deltas; treat them as real progress.
                _set_progress()
            elif itype == "message":
                # Completed text/refusal blocks are real content progress even without deltas.
                parts: list[Any] = []
                for key in ("content", "summary"):
                    val = item.get(key)
                    if isinstance(val, list):
                        parts.extend(val)
                if any(isinstance(p, dict) and (p.get("text") or p.get("refusal")) for p in parts) or item.get("text"):
                    _set_progress()
        elif etype == "response.completed":
            _set_progress()
            completed = evt.get("response") if isinstance(evt.get("response"), dict) else evt
            if completed.get("status") == "failed":
                _raise_stream_error(completed.get("error") or {})
            return True
        elif etype == "response.incomplete":
            _set_progress()
            completed = evt.get("response") if isinstance(evt.get("response"), dict) else evt
            details = completed.get("incomplete_details") or {}
            incomplete_reason = str(details.get("reason") or "incomplete") if isinstance(details, dict) else "incomplete"
            return True
        elif etype in ("response.failed", "error"):
            # The reference shows the event `error` with its code and message at the top, and others have seen them inside.
            _raise_stream_error(evt.get("error") or (evt.get("response") or {}).get("error") or {key: evt[key] for key in ("code", "message") if evt.get(key)})
        return False

    def _process_line(raw_line: bytes) -> bool:
        nonlocal event_name
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data_lines:
                return _dispatch()
            event_name = ""
            return False
        if line.startswith(":"):
            return False
        if line.startswith("event:"):
            val = line[6:]
            event_name = (val[1:] if val.startswith(" ") else val).strip()
        elif line.startswith("data:"):
            val = line[5:]
            data_lines.append(val[1:] if val.startswith(" ") else val)
        return False

    # Prefer bounded chunk reads (read1 / read) so an unbounded single line or silent socket
    # cannot block indefinitely or exhaust memory before deadline/size checks run.
    read_fn = getattr(resp, "read1", None)
    if not callable(read_fn):
        read_fn = getattr(resp, "read", None)

    done = False
    use_watchdog = (sock is not None) and (max_total_s > 0 or max_no_progress_s > 0) and (clock is None)
    try:
        if use_watchdog:
            wd_thread = threading.Thread(target=_watchdog_loop, name="anima-sse-watchdog", daemon=True)
            wd_thread.start()

        if callable(read_fn):
            line_buf = bytearray()
            while not done:
                rem = _check_deadlines()
                if sock is not None and rem is not None:
                    try:
                        sock.settimeout(max(0.05, rem))
                    except Exception:
                        pass
                try:
                    chunk = read_fn(_SSE_READ_CHUNK_BYTES)
                except (TimeoutError, socket.timeout):
                    r_code, r_detail = _timeout_reason()
                    _abort_runaway(r_code, r_detail)
                except Exception:
                    _check_watchdog_abort()
                    raise
                _check_watchdog_abort()
                _check_deadlines()
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", errors="replace")
                line_buf.extend(chunk)
                while True:
                    nl = line_buf.find(b"\n")
                    if nl == -1:
                        if max_line_bytes > 0 and len(line_buf) > max_line_bytes:
                            _abort_runaway("max_line_bytes", f"single SSE line exceeded {max_line_bytes} bytes")
                        if max_stream_bytes > 0 and (bytes_read + len(line_buf)) > max_stream_bytes:
                            bytes_read += len(line_buf)
                            _abort_runaway("max_stream_bytes", f"exceeded {max_stream_bytes} bytes")
                        break
                    raw_line = bytes(line_buf[: nl + 1])
                    del line_buf[: nl + 1]
                    if max_line_bytes > 0 and len(raw_line) > max_line_bytes:
                        _abort_runaway("max_line_bytes", f"single SSE line exceeded {max_line_bytes} bytes")
                    bytes_read += len(raw_line)
                    if max_stream_bytes > 0 and bytes_read > max_stream_bytes:
                        _abort_runaway("max_stream_bytes", f"exceeded {max_stream_bytes} bytes")
                    if _process_line(raw_line):
                        done = True
                        break
            if not done and line_buf:
                if max_line_bytes > 0 and len(line_buf) > max_line_bytes:
                    _abort_runaway("max_line_bytes", f"single SSE line exceeded {max_line_bytes} bytes")
                bytes_read += len(line_buf)
                if max_stream_bytes > 0 and bytes_read > max_stream_bytes:
                    _abort_runaway("max_stream_bytes", f"exceeded {max_stream_bytes} bytes")
                done = _process_line(bytes(line_buf))
                line_buf.clear()
        else:
            for raw_line in resp:
                bytes_read += len(raw_line)
                if max_line_bytes > 0 and len(raw_line) > max_line_bytes:
                    _abort_runaway("max_line_bytes", f"single SSE line exceeded {max_line_bytes} bytes")
                if max_stream_bytes > 0 and bytes_read > max_stream_bytes:
                    _abort_runaway("max_stream_bytes", f"exceeded {max_stream_bytes} bytes")
                _check_deadlines()
                if _process_line(raw_line):
                    done = True
                    break

        if completed is None and data_lines:
            _dispatch()
    finally:
        with wd_lock:
            wd_done = True
        wd_stop.set()
        if wd_thread is not None:
            wd_thread.join(timeout=1.0)
        if wd_sock is not None:
            try:
                wd_sock.close()
            except Exception:
                pass
        if aborted:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        if telemetry is not None:
            log.debug("Responses SSE counters %s", telemetry.snapshot())

    # Never return a successful reply if the watchdog fired or the absolute wall-clock deadline expired.
    _check_watchdog_abort()
    if max_total_s > 0 and (now_mono() - started_mono) > max_total_s:
        _abort_runaway("max_stream_duration", f"exceeded {max_total_s:.0f}s wall-clock")

    if completed is None:
        if delta_text or delta_refusal or done_tool_calls:
            return Reply(
                text="".join(delta_text).strip() or "".join(delta_refusal).strip(),
                thinking="".join(delta_thinking).strip(),
                tool_calls=done_tool_calls,
                stop_reason="refusal" if (delta_refusal and not delta_text) else "incomplete",
            )
        raise ProviderError("ChatGPT stream ended before response.completed", retryable=True)

    texts: list[str] = []
    refusals: list[str] = []
    thoughts: list[str] = []
    tool_calls: list[ToolCall] = []
    for item in completed.get("output") or []:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "reasoning":
            for part in item.get("summary") or []:
                if isinstance(part, dict) and part.get("text"):
                    thoughts.append(str(part["text"]))
        elif itype == "message":
            for part in item.get("content") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "output_text" and part.get("text"):
                    texts.append(str(part["text"]))
                elif part.get("type") == "refusal" and part.get("refusal"):
                    refusals.append(str(part["refusal"]))
        elif itype == "function_call":
            name = str(item.get("name") or "").strip()
            if name:
                tool_calls.append(ToolCall(
                    id=str(item.get("call_id") or f"cgpt_{uuid.uuid4().hex[:10]}"),
                    name=name,
                    arguments=safe_json_loads(item.get("arguments")),
                ))

    final_text = "\n".join(texts).strip() or "".join(delta_text).strip()
    refusal_text = "\n".join(refusals).strip() or "".join(delta_refusal).strip()
    stop_reason = incomplete_reason or str(completed.get("status") or "completed")
    if refusal_text and not final_text:
        final_text = refusal_text
        stop_reason = "refusal"

    usage_raw = completed.get("usage") or {}
    return Reply(
        text=final_text,
        thinking="\n\n".join(thoughts).strip() or "".join(delta_thinking).strip(),
        tool_calls=tool_calls or done_tool_calls,
        stop_reason=stop_reason,
        usage=Usage(
            input_tokens=int(usage_raw.get("input_tokens") or 0),
            output_tokens=int(usage_raw.get("output_tokens") or 0),
        ),
    )
