"""Sign in with ChatGPT (OpenAI OAuth PKCE + Responses API SSE) for Anima.

Allows beings to run on the creator's ChatGPT Plus/Pro/Codex subscription via
`chatgpt:<model>` with automatic browser verification and token refresh.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from .base import ProviderError, Reply, ToolCall, Usage, safe_json_loads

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
        raise ProviderError(f"ChatGPT OAuth network error ({url}): {exc}", retryable=True) from None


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
        self.issuer = issuer.rstrip("/")
        self.authorize_url = authorize_url
        self.token_url = token_url
        self.revoke_url = revoke_url
        self.jwks_url = jwks_url
        self.api_url = api_url.rstrip("/")
        self._lock = threading.RLock()
        self._pending_lock = threading.Lock()
        self._pending_status: dict[str, Any] = {"state": "idle"}
        self._jwks_cache: tuple[float, list[dict[str, Any]]] | None = None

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
        if not self.auth_path.exists():
            return {}
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self, data: dict[str, Any]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.auth_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.auth_path)

    def status(self) -> dict[str, Any]:
        with self._lock:
            rec = self._load()
        connected = bool(rec.get("access_token") and rec.get("refresh_token"))
        with self._pending_lock:
            pending = dict(self._pending_status)
        return {
            "connected": connected,
            "email": rec.get("email") or "",
            "usage_url": USAGE_URL,
            "pending": pending,
        }

    def disconnect(self) -> None:
        with self._lock:
            rec = self._load()
            rt = str(rec.get("refresh_token") or "").strip()
            at = str(rec.get("access_token") or "").strip()
            cid = str(rec.get("client_id") or "").strip()
            if cid and cid != FIRST_CLIENT:
                if rt:
                    try:
                        _form_post(
                            self.revoke_url,
                            {"token": rt, "token_type_hint": "refresh_token", "client_id": cid},
                            timeout=8.0,
                        )
                    except Exception:
                        pass
                elif at:
                    try:
                        _form_post(
                            self.revoke_url,
                            {"token": at, "token_type_hint": "access_token", "client_id": cid},
                            timeout=8.0,
                        )
                    except Exception:
                        pass
            # Keep host_id and valid issued client_id for future re-sign-in, strip all tokens
            cleaned: dict[str, Any] = {}
            if rec.get("host_id"):
                cleaned["host_id"] = rec["host_id"]
            if cid and cid != FIRST_CLIENT:
                cleaned["client_id"] = cid
            self._save(cleaned)
        with self._pending_lock:
            self._pending_status = {"state": "idle"}

    def begin_oauth(self, *, open_browser: bool = True, timeout: float = 300.0) -> dict[str, Any]:
        """Start local callback server, build verification URL, and finish sign-in in background."""
        with self._lock:
            rec = self._load()
            if not rec.get("host_id"):
                rec["host_id"] = f"urn:uuid:{uuid.uuid4()}"
                self._save(rec)
            saved_cid = str(rec.get("client_id") or "").strip()
            client_id = saved_cid if (saved_cid and saved_cid != FIRST_CLIENT) else FIRST_CLIENT
            host_id = str(rec["host_id"])

        verifier, challenge = _pkce_pair()
        state = _b64url(secrets.token_bytes(24))
        nonce = _b64url(secrets.token_bytes(24))
        result_box: dict[str, Any] = {}
        got_callback = threading.Event()

        class CallbackHandler(BaseHTTPRequestHandler):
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
                result_box["params"] = qs
                got_callback.set()
                html = (
                    "<!doctype html><html><body style='font-family:system-ui;padding:40px;text-align:center'>"
                    "<h2>Connected to Anima</h2>"
                    "<p>You can close this tab and return to Anima.</p>"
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
            cleaned = str(raw_url or "").strip()
            if not cleaned:
                return False
            parsed = urllib.parse.urlparse(cleaned)
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}
            if not qs.get("code") and not qs.get("error"):
                return False
            if not hmac.compare_digest(str(qs.get("state") or ""), state):
                return False
            result_box["params"] = qs
            got_callback.set()
            return True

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
            self._pending_status = {"state": "waiting", "url": auth_url}

        def _finish() -> None:
            srv.timeout = 1.0
            deadline = time.monotonic() + timeout
            try:
                while not got_callback.is_set() and time.monotonic() < deadline:
                    srv.handle_request()
            finally:
                srv.server_close()

            if not got_callback.is_set():
                with self._pending_lock:
                    self._pending_status = {"state": "error", "error": "Sign-in timed out."}
                return

            cb = result_box.get("params") or {}
            if cb.get("error"):
                with self._pending_lock:
                    self._pending_status = {"state": "error", "error": str(cb.get("error_description") or cb["error"])}
                return

            cb_iss = str(cb.get("iss") or "").strip().rstrip("/")
            if cb_iss and cb_iss != self.issuer:
                with self._pending_lock:
                    self._pending_status = {"state": "error", "error": f"Callback issuer mismatch: '{cb_iss}'."}
                return

            code = str(cb.get("code") or "")
            cb_client = str(cb.get("client_id") or "").strip()
            if client_id == FIRST_CLIENT:
                if not cb_client or cb_client == FIRST_CLIENT:
                    with self._pending_lock:
                        self._pending_status = {
                            "state": "error",
                            "error": "Authorization callback did not return an issued client_id.",
                        }
                    return
                final_client = cb_client
            else:
                if cb_client == FIRST_CLIENT:
                    with self._pending_lock:
                        self._pending_status = {
                            "state": "error",
                            "error": "Authorization callback returned invalid placeholder client_id.",
                        }
                    return
                final_client = cb_client or client_id

            if not code:
                with self._pending_lock:
                    self._pending_status = {"state": "error", "error": "No authorization code returned."}
                return

            try:
                status, data = _form_post(self.token_url, {
                    "grant_type": "authorization_code",
                    "client_id": final_client,
                    "code": code,
                    "code_verifier": verifier,
                    "redirect_uri": redirect_uri,
                    "resource": RESOURCE,
                })
                if status != 200 or not data.get("access_token"):
                    raise ProviderError(f"Token exchange failed (HTTP {status}): {data.get('error', 'unknown')}")

                granted_scopes = _extract_granted_scopes(data, cb)
                if PLAN_SCOPE not in granted_scopes:
                    raise ProviderError(
                        f"ChatGPT sign-in did not grant required scope '{PLAN_SCOPE}'. "
                        "Ensure your account has an active ChatGPT Plus/Pro/Codex plan with direct token usage."
                    )

                id_token = str(data.get("id_token") or "")
                claims = self._verify_id_token_with_jwks(
                    id_token,
                    expected_audience=final_client,
                    expected_nonce=nonce,
                )
                expires_in = float(data.get("expires_in") or 3600)
                with self._lock:
                    cur = self._load()
                    cur.update({
                        "host_id": host_id,
                        "client_id": final_client,
                        "access_token": str(data["access_token"]),
                        "refresh_token": str(data.get("refresh_token") or cur.get("refresh_token") or ""),
                        "expires_at": time.time() + min(expires_in, 86400.0),
                        "email": str(claims.get("email") or ""),
                        "subject": str(claims.get("sub") or ""),
                        "scope": " ".join(sorted(granted_scopes)),
                    })
                    self._save(cur)
                with self._pending_lock:
                    self._pending_status = {"state": "connected", "email": str(claims.get("email") or "")}
            except Exception as exc:
                with self._pending_lock:
                    self._pending_status = {"state": "error", "error": str(exc)}

        thread = threading.Thread(target=_finish, name="anima-chatgpt-oauth", daemon=True)
        thread.start()
        if open_browser:
            webbrowser.open(auth_url)
        return {
            "url": auth_url,
            "redirect_uri": redirect_uri,
            "thread": thread,
            "submit_callback_url": submit_callback_url,
        }

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            rec = self._load()
            token = str(rec.get("access_token") or "")
            refresh = str(rec.get("refresh_token") or "")
            client_id = str(rec.get("client_id") or "").strip()
            expires_at = float(rec.get("expires_at") or 0.0)
            if not token:
                raise ProviderError("ChatGPT subscription is not connected. Click 'Connect ChatGPT' in Settings or run `anima chatgpt connect`.")
            now_ts = time.time()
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

            status, data = _form_post(self.token_url, {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh,
                "resource": RESOURCE,
            })
            if status != 200 or not data.get("access_token"):
                err_code = str(data.get("error") or "").strip().lower()
                if status in (400, 401) and err_code in ("invalid_grant", "invalid_client", "unauthorized_client"):
                    cleaned: dict[str, Any] = {}
                    if rec.get("host_id"):
                        cleaned["host_id"] = rec["host_id"]
                    if err_code != "invalid_client" and client_id != FIRST_CLIENT:
                        cleaned["client_id"] = client_id
                    self._save(cleaned)
                raise ProviderError(
                    f"ChatGPT token refresh failed (HTTP {status}: {err_code or 'error'}). Please reconnect ChatGPT subscription.",
                    retryable=status in (429, 500, 502, 503, 504),
                    status=status,
                )

            if data.get("scope"):
                refreshed_scopes = _extract_granted_scopes(data)
                if PLAN_SCOPE not in refreshed_scopes:
                    raise ProviderError(
                        f"Refreshed ChatGPT token is missing required scope '{PLAN_SCOPE}'. Please reconnect ChatGPT subscription.",
                        status=403,
                    )
                rec["scope"] = " ".join(sorted(refreshed_scopes))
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
            if data.get("refresh_token"):
                rec["refresh_token"] = str(data["refresh_token"])
            rec["expires_at"] = time.time() + min(float(data.get("expires_in") or 3600), 86400.0)
            self._save(rec)
            return rec["access_token"]

    def list_models(self, *, timeout: float = 10.0) -> list[dict[str, Any]]:
        url = f"{self.api_url}/models"
        opener = _http_opener(url)
        data: dict[str, Any] | None = None
        for attempt in (0, 1):
            token = self.get_access_token(force_refresh=(attempt == 1))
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
                    continue
                raise ProviderError(f"Failed to list ChatGPT models (HTTP {exc.code}): {exc.reason}", retryable=exc.code in (429, 500, 502, 503, 504), status=exc.code) from None
            except Exception as exc:
                raise ProviderError(f"Failed to list ChatGPT models: {exc}", retryable=True) from None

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


def complete_chatgpt(
    auth: ChatGPTAuth,
    *,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    timeout: float = 180.0,
) -> Reply:
    """Call OpenAI Responses API (/v1/responses, SSE stream) using the ChatGPT subscription token."""
    payload: dict[str, Any] = {
        "model": model,
        "instructions": system or "You are a helpful autonomous being.",
        "input": _to_responses_input(messages),
        "store": False,
        "stream": True,
    }
    if tools:
        payload["tools"] = [
            {
                "type": "function",
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters") or {"type": "object", "properties": {}},
            }
            for t in tools
        ]

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = f"{auth.api_url}/responses"
    opener = _http_opener(url)

    for attempt in (0, 1):
        token = auth.get_access_token(force_refresh=(attempt == 1))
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
            with opener.open(req, timeout=timeout) as resp:
                return _read_sse_response(resp)
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                continue
            err_text = ""
            try:
                err_text = exc.read(4096).decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            retryable = exc.code in (408, 429, 500, 502, 503, 504)
            raise ProviderError(
                f"ChatGPT plan error HTTP {exc.code}: {err_text or exc.reason}",
                retryable=retryable,
                status=exc.code,
            ) from None
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"ChatGPT plan request failed: {exc}", retryable=True) from None

    raise ProviderError("ChatGPT authentication failed after refresh.", status=401)


def _read_sse_response(resp: Any) -> Reply:
    completed: dict[str, Any] | None = None
    incomplete_reason = ""
    delta_text: list[str] = []
    delta_thinking: list[str] = []
    delta_refusal: list[str] = []
    done_tool_calls: list[ToolCall] = []
    event_name = ""
    data_lines: list[str] = []

    def _raise_stream_error(err_obj: Any) -> None:
        code = str(err_obj.get("code") or "") if isinstance(err_obj, dict) else ""
        msg = str(err_obj.get("message") or err_obj) if isinstance(err_obj, dict) else str(err_obj)
        low = f"{code} {msg}".lower()
        is_limit = "limit" in low or "rate" in low or "quota" in low
        is_server = "server_error" in low or "overloaded" in low or "unavailable" in low
        raise ProviderError(
            f"ChatGPT stream error ({code or 'error'}): {msg}",
            retryable=is_limit or is_server,
            status=429 if is_limit else (503 if is_server else 400),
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
        if etype == "response.output_text.delta" and isinstance(evt.get("delta"), str):
            delta_text.append(evt["delta"])
        elif etype == "response.reasoning_summary_text.delta" and isinstance(evt.get("delta"), str):
            delta_thinking.append(evt["delta"])
        elif etype == "response.refusal.delta" and isinstance(evt.get("delta"), str):
            delta_refusal.append(evt["delta"])
        elif etype == "response.output_item.done" and isinstance(evt.get("item"), dict):
            item = evt["item"]
            if item.get("type") == "function_call":
                name = str(item.get("name") or "").strip()
                if name:
                    done_tool_calls.append(ToolCall(
                        id=str(item.get("call_id") or f"cgpt_{uuid.uuid4().hex[:10]}"),
                        name=name,
                        arguments=safe_json_loads(item.get("arguments")),
                    ))
        elif etype == "response.completed":
            completed = evt.get("response") if isinstance(evt.get("response"), dict) else evt
            if completed.get("status") == "failed":
                _raise_stream_error(completed.get("error") or "response failed")
            return True
        elif etype == "response.incomplete":
            completed = evt.get("response") if isinstance(evt.get("response"), dict) else evt
            details = completed.get("incomplete_details") or {}
            incomplete_reason = str(details.get("reason") or "incomplete") if isinstance(details, dict) else "incomplete"
            return True
        elif etype in ("response.failed", "error"):
            err = evt.get("error") or (evt.get("response") or {}).get("error") or {}
            _raise_stream_error(err)
        return False

    for raw_line in resp:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data_lines:
                if _dispatch():
                    break
            else:
                event_name = ""
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            val = line[6:]
            event_name = (val[1:] if val.startswith(" ") else val).strip()
        elif line.startswith("data:"):
            val = line[5:]
            data_lines.append(val[1:] if val.startswith(" ") else val)

    if completed is None and data_lines:
        _dispatch()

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
