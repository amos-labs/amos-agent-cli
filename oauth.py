"""Browser authorization-code flow with PKCE for configured MCP issuers."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

from services import request

AMOS_PLATFORM_ORIGINS = frozenset({
    "https://app.amoslabs.com",
    "https://platform.custom.amoslabs.com",
})
AMOS_PLATFORM_NETLOCS = frozenset({urlsplit(item).netloc for item in AMOS_PLATFORM_ORIGINS})


def oauth_request(stage, url, *args):
    try:
        return request(url, *args)
    except (OSError, ValueError) as error:
        raise ValueError(f"OAuth {stage} failed ({error}).") from None


def token_file(name):
    if not name or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for c in name):
        raise ValueError("Invalid MCP profile name.")
    from state_paths import state_directory
    return state_directory() / (name + ".json")


def store(name, token, client_id):
    path = token_file(name)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        json.dump({"token": token, "client_id": client_id, "saved_at": time.time()}, output)
        temporary = Path(output.name)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def load_token(name, profile):
    if token := os.environ.get(profile["token_env"]):
        return token.strip()
    path = token_file(name)
    if not path.is_file():
        raise ValueError(f"Run --login-mcp {name} or set {profile['token_env']}.")
    stored = json.loads(path.read_text())
    token = stored["token"]
    if time.time() >= stored["saved_at"] + float(token.get("expires_in", 3600)) - 30:
        if not token.get("refresh_token"):
            raise ValueError(f"OAuth session expired. Run --login-mcp {name}.")
        metadata = issuer_metadata(profile)
        refreshed = exchange(metadata, {
            "grant_type": "refresh_token", "refresh_token": token["refresh_token"],
            "client_id": stored["client_id"],
        })
        refreshed.setdefault("refresh_token", token["refresh_token"])
        if token.get("tenant_id"):
            refreshed.setdefault("tenant_id", token["tenant_id"])
        store(name, refreshed, stored["client_id"])
        token = refreshed
    return token["access_token"]


def issuer_metadata(profile):
    issuer = profile["issuer"].rstrip("/")
    metadata, _ = oauth_request("discovery", issuer + "/.well-known/oauth-authorization-server")
    discovered = metadata.get("issuer", "").rstrip("/")
    issuer_matches = discovered == issuer or (
        issuer in AMOS_PLATFORM_ORIGINS and discovered in AMOS_PLATFORM_ORIGINS
    )
    if not issuer_matches or "S256" not in metadata.get("code_challenge_methods_supported", []):
        raise ValueError("Unexpected OAuth issuer or missing PKCE support.")
    permitted = {urlsplit(issuer).netloc, urlsplit(profile["url"]).netloc,
                 urlsplit(profile.get("authorization_origin", issuer)).netloc}
    if issuer in AMOS_PLATFORM_ORIGINS or discovered in AMOS_PLATFORM_ORIGINS:
        permitted |= AMOS_PLATFORM_NETLOCS
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        url = urlsplit(metadata[key])
        if url.scheme != "https" or url.netloc not in permitted:
            raise ValueError(f"Unexpected OAuth {key}.")
    return metadata


def exchange(metadata, fields):
    token, _ = oauth_request("token exchange", metadata["token_endpoint"], urlencode(fields).encode(),
                             {"Content-Type": "application/x-www-form-urlencoded"})
    if not token.get("access_token") or token.get("token_type", "").lower() != "bearer":
        raise ValueError("OAuth issuer did not return a bearer access token.")
    return token


def login(name, profile):
    phone_review = name == "amos-coding-review"
    metadata = issuer_metadata(profile)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    callback = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path != "/callback" or query.get("state") != [state]:
                self.send_error(400, "Invalid OAuth callback.")
                return
            callback.update(query)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            if phone_review:
                message = ("Authorization received. Return to AMOS to finish connecting phone review."
                           if query.get("code") else
                           "Sign-in was not completed. Return to AMOS to try phone-review setup again.")
            else:
                message = "Authorization response received. Return to your terminal."
            self.wfile.write(message.encode("utf-8"))

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        redirect = f"http://127.0.0.1:{server.server_port}/callback"
        registration, _ = oauth_request("client registration", metadata["registration_endpoint"], {
            "client_name": "AMOS Phone Review" if phone_review else "Local coding harness",
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        })
        client_id = registration["client_id"]
        url = metadata["authorization_endpoint"] + "?" + urlencode({
            "client_id": client_id, "response_type": "code", "redirect_uri": redirect,
            "state": state, "scope": " ".join(profile["scopes"]), "resource": profile["url"],
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        print(f"Authorize {name} in your browser. If it does not open, visit\n{url}", file=sys.stderr)
        webbrowser.open(url)
        server.timeout = 1
        deadline = time.monotonic() + 180
        while not callback and time.monotonic() < deadline:
            server.handle_request()
    if not callback.get("code"):
        raise ValueError("OAuth authorization was declined or timed out.")
    token = exchange(metadata, {
        "grant_type": "authorization_code", "code": callback["code"][0],
        "redirect_uri": redirect, "client_id": client_id, "code_verifier": verifier,
        "resource": profile["url"],
    })
    store(name, token, client_id)
    print(f"Signed in to {name}.")


def _issuer_base(profile):
    issuer = (profile.get("issuer") or "").rstrip("/")
    if not issuer:
        raise ValueError("MCP profile does not declare an OAuth issuer.")
    if issuer in AMOS_PLATFORM_ORIGINS:
        env_base = os.environ.get("AMOS_BASE_URL", "").strip().rstrip("/")
        if env_base:
            return env_base
    return issuer


def _auth_headers(name, profile):
    return {"Authorization": f"Bearer {load_token(name, profile)}"}


def list_tenants(name, profile):
    """Fetch every company/micro-business the signed-in identity belongs to."""
    url = _issuer_base(profile) + "/oauth/tenants"
    body, _ = oauth_request("list tenants", url, None, _auth_headers(name, profile))
    return body


def switch_tenant(name, profile, tenant_id):
    """Rotate the live OAuth bearer token to a different company under the same identity."""
    tenant_id = (tenant_id or "").strip()
    if not tenant_id:
        raise ValueError("tenant_id is required to switch companies.")
    url = _issuer_base(profile) + "/oauth/switch-tenant"
    switched, _ = oauth_request(
        "switch tenant",
        url,
        {"tenant_id": tenant_id},
        _auth_headers(name, profile),
    )
    if not switched.get("access_token") or switched.get("token_type", "").lower() != "bearer":
        raise ValueError("OAuth tenant switch did not return a bearer access token.")
    path = token_file(name)
    client_id = ""
    if path.is_file():
        stored = json.loads(path.read_text())
        client_id = stored.get("client_id", "")
        if not switched.get("refresh_token") and stored.get("token", {}).get("refresh_token"):
            switched["refresh_token"] = stored["token"]["refresh_token"]
    switched.setdefault("tenant_id", tenant_id)
    store(name, switched, client_id)
    return switched


def create_tenant(name, profile, organization_name, *, slug=None, switch=True):
    """Self-serve create a new micro-business company under the signed-in identity."""
    org = (organization_name or "").strip()
    if not org:
        raise ValueError("organization_name is required.")
    payload = {"organization_name": org}
    if slug and slug.strip():
        payload["slug"] = slug.strip()
    url = _issuer_base(profile) + "/api/v1/auth/tenants"
    created, _ = oauth_request("create tenant", url, payload, _auth_headers(name, profile))
    new_tenant_id = created.get("tenant_id")
    if switch and new_tenant_id:
        switch_tenant(name, profile, str(new_tenant_id))
    return created


def portfolio_inbox(name, profile):
    """Fetch cross-business pending approvals, 30d revenue, and published site counts."""
    url = _issuer_base(profile) + "/api/v1/auth/portfolio/inbox"
    body, _ = oauth_request("portfolio inbox", url, None, _auth_headers(name, profile))
    return body
