"""OAuth discovery for direct, same-origin HTTPS MCP sign-in."""

from __future__ import annotations

import re
import urllib.error
from urllib.parse import urlsplit

from ..tools import mcp_access as access


def _check(url: str, origin: str) -> str:
    if not access.endpoint(url) or "https://" + urlsplit(url).netloc != origin:
        raise ValueError("Unsupported authorization origin.")
    return url


def _first(urls: list[str]) -> dict | None:
    for url in dict.fromkeys(urls):
        try:
            return access.fetch_json(url)
        except urllib.error.HTTPError as error:
            error.close()
            if error.code not in (404, 405):
                raise
    return None


def _discover(url: str, origin: str, hints: dict) -> tuple[str, str]:
    location = hints.get("resource_metadata")
    root = origin + "/.well-known/oauth-protected-resource"
    if location:
        metadata = access.fetch_json(_check(location, origin))
    else:
        path = urlsplit(url).path.rstrip("/")
        metadata = _first([root + path, root])
    issuer = origin
    scope = hints.get("scope", "")
    if metadata is not None:
        if metadata.get("resource") != url:
            raise ValueError("Unrelated resource.")
        servers = metadata.get("authorization_servers", [])
        if not isinstance(servers, list):
            raise ValueError("Missing issuer.")
        issuer = next((s for s in servers if access.endpoint(s) and urlsplit(s).netloc == urlsplit(url).netloc), "")
        _check(issuer, origin)
    if scope and not re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]+(?: [\x21\x23-\x5b\x5d-\x7e]+)*", scope):
        raise ValueError("Invalid scope.")
    if len(scope) > 1024:
        raise ValueError("Invalid scope.")
    return issuer, scope


def register(url: str, redirect: str, hints: dict | None = None) -> tuple[str, dict, str, bool]:
    origin = "https://" + urlsplit(url).netloc
    # Built-in services have a known issuer. Custom services may use a path on the same origin.
    issuer, scope = _discover(url, origin, hints) if hints is not None else (origin, "")
    path = urlsplit(issuer).path.rstrip("/")
    doc = _first([origin + "/.well-known/oauth-authorization-server" + path,
                  origin + "/.well-known/openid-configuration" + path,
                  origin + path + "/.well-known/openid-configuration"])
    if (not doc or doc.get("issuer") != issuer or "S256" not in doc.get("code_challenge_methods_supported", [])
            or "none" not in doc.get("token_endpoint_auth_methods_supported", ["none"])):
        raise ValueError("Unsupported issuer.")
    for field in ("authorization_endpoint", "registration_endpoint", "token_endpoint"):
        _check(doc[field], origin)
    grants = ["authorization_code"]
    if "refresh_token" in doc.get("grant_types_supported", []):
        grants.append("refresh_token")
    app = access.fetch_json(doc["registration_endpoint"], payload={
        "client_name": "Anima", "redirect_uris": [redirect], "grant_types": grants,
        "response_types": ["code"], "token_endpoint_auth_method": "none",
    })
    if app.get("token_endpoint_auth_method", "none") != "none":
        raise ValueError("Unsupported registration.")
    client = {"client_id": access.token(app["client_id"]), "token_endpoint": doc["token_endpoint"], "resource": url}
    if scope:
        client["scope"] = scope
    return doc["authorization_endpoint"], client, issuer, bool(doc.get("authorization_response_iss_parameter_supported"))
