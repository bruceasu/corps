"""OAuth for registered public model clients."""

import base64
import hashlib
import json
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from _runtime.model_catalog import configured_providers
from .credential_store import _auth_lock, _credential


def oauth_config(provider):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", provider):
        raise ValueError("Invalid provider name")
    record = configured_providers().get(provider, {})
    data = record.get("oauth")
    if not isinstance(data, dict):
        raise ValueError("Configure an OAuth public client for this provider in models.json")
    for name in ("authorizationUrl", "tokenUrl"):
        url = urlsplit(data.get(name, ""))
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError(f"OAuth {name} must be an HTTPS URL without query or credentials")
    redirect = urlsplit(data.get("redirectUri", ""))
    if (redirect.scheme != "http" or redirect.hostname != "127.0.0.1" or redirect.port is None or redirect.port == 0
            or not redirect.path or redirect.username or redirect.password or redirect.query or redirect.fragment):
        raise ValueError("OAuth redirectUri must specify a local 127.0.0.1 port and path")
    client_id = data.get("clientId")
    scopes = data.get("scope", "")
    if not isinstance(client_id, str) or not client_id or not isinstance(scopes, str):
        raise ValueError("OAuth clientId and scope must be text")
    fixed = {name: data[name] for name in ("authorizationUrl", "tokenUrl", "redirectUri", "clientId")}
    return {**fixed, "scope": scopes, "resource": record.get("baseUrl", "")}


def registration_digest(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def authorization_request(config):
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    parameters = {"response_type": "code", "client_id": config["clientId"], "redirect_uri": config["redirectUri"],
                  "scope": config["scope"], "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    return config["authorizationUrl"] + "?" + urlencode(parameters), verifier, state


def callback_code(url, config, expected_state):
    reply = urlsplit(url)
    target = urlsplit(config["redirectUri"])
    if (reply.scheme, reply.netloc, reply.path) != (target.scheme, target.netloc, target.path) or reply.fragment:
        raise ValueError("OAuth response has the wrong redirect address")
    query = parse_qs(reply.query, max_num_fields=24)
    state = query.get("state", [])
    code = query.get("code", [])
    if len(state) != 1 or not state[0].isascii() or not secrets.compare_digest(state[0], expected_state):
        raise ValueError("OAuth response did not match this login")
    if query.get("error") or len(code) != 1 or len(code[0]) > 1024:
        raise ValueError("OAuth consent was denied or did not return an authorization code")
    return code[0]


def exchange(config, **grant):
    try:
        with requests.post(config["tokenUrl"], data={"client_id": config["clientId"], **grant},
                           allow_redirects=False, timeout=15) as response:
            if response.status_code != 200:
                raise RuntimeError(f"OAuth token endpoint returned HTTP {response.status_code}")
            payload = response.json()
    except (requests.RequestException, ValueError):
        raise RuntimeError("OAuth token exchange failed") from None
    if not isinstance(payload, dict) or str(payload.get("token_type", "Bearer")).lower() != "bearer":
        raise RuntimeError("The provider did not return a bearer token")
    access = payload.get("access_token")
    refresh = payload.get("refresh_token", grant.get("refresh_token"))
    ttl = payload.get("expires_in")
    if (not isinstance(access, str) or not 0 < len(access) <= 32768 or not re.fullmatch(r"[A-Za-z0-9._~+/\-]+=*", access)
            or refresh is not None and (not isinstance(refresh, str) or not 0 < len(refresh) <= 32768)
            or type(ttl) is not int or ttl <= 0):
        raise RuntimeError("OAuth token response is missing valid credentials or expiry")
    return {"access_token": access, "refresh_token": refresh, "expires_at": int(time.time()) + ttl,
            "registration": registration_digest(config)}


def access_token(provider, *, expected_resource):
    config = oauth_config(provider)
    if config["resource"] != expected_resource:
        raise ValueError("The configured resource URL has changed. Sign in again.")
    def matching():
        current = _credential(provider)
        if current is None or current.get("registration") != registration_digest(config):
            raise RuntimeError("No matching OAuth sign-in. Sign in again.")
        return current

    current = matching()
    if current["expires_at"] > int(time.time()) + 60:
        return current["access_token"]
    with _auth_lock(provider):
        current = matching()
        if current["expires_at"] > int(time.time()) + 60:
            return current["access_token"]
        if not current.get("refresh_token"):
            raise RuntimeError("The OAuth session expired. Sign in again.")
        current = exchange(config, grant_type="refresh_token", refresh_token=current["refresh_token"])
        _credential(provider, value=current)
        return current["access_token"]
