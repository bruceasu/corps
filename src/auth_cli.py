"""Opt-in OAuth for user-registered public native clients."""

import argparse
import base64
import ctypes
import getpass
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import time
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from _runtime.model_catalog import configured_providers
from resources import config_dir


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


def wait_browser(config, url, state, wait_seconds=180):
    target = urlsplit(config["redirectUri"])
    accepted = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def setup(self):
            self.request.settimeout(2)
            super().setup()

        def do_GET(self):
            if self.headers.get("Host") != target.netloc or not self.path.startswith("/") or self.path.startswith("//"):
                self.send_error(400, "Invalid local callback")
                return
            try:
                code = callback_code(f"{target.scheme}://{target.netloc}{self.path}", config, state)
            except ValueError:
                self.send_error(400, "Invalid or denied OAuth callback")
                return
            accepted.append(code)
            message = b"Authorization received. Return to Corps."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(message)))
            self.end_headers()
            self.wfile.write(message)

    with HTTPServer((target.hostname, target.port), Handler) as server:
        server.timeout = 0.5
        if not webbrowser.open(url):
            print(f"Open this authorization URL in your browser:\n{url}")
        deadline = time.monotonic() + wait_seconds
        while not accepted and time.monotonic() < deadline:
            server.handle_request()
    if not accepted:
        raise TimeoutError("OAuth login timed out")
    return accepted[0]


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


def _win_crypt(data, *, decrypt=False):
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    function = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    backing = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source, result = Blob(len(data), backing), Blob()
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError("Windows could not access the saved Corps credential")
    try:
        return ctypes.string_at(result.data, result.length)
    finally:
        kernel.LocalFree(result.data)


@contextmanager
def _auth_lock(provider):
    folder = config_dir() / "auth"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f".{provider}.lock").open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def credential(provider, *, value=None, delete=False):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", provider):
        raise ValueError("Invalid provider name")
    if delete or value is not None:
        with _auth_lock(provider):
            return _credential(provider, value=value, delete=delete)
    return _credential(provider)


def _credential(provider, *, value=None, delete=False):
    if os.name == "nt":
        path = config_dir() / "auth" / f"{provider}.dpapi"
        if delete:
            path.unlink(missing_ok=True)
        elif value is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            protected = _win_crypt(json.dumps(value).encode("utf-8"))
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
                temporary = file.name
                file.write(protected)
            try:
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        elif path.is_file():
            return json.loads(_win_crypt(path.read_bytes(), decrypt=True))
        return None
    try:
        import keyring
    except ImportError:
        raise RuntimeError("A system keyring is required to save OAuth credentials on this platform") from None
    secure = ("keyring.backends.SecretService", "keyring.backends.libsecret", "keyring.backends.macOS", "keyring.backends.kwallet")
    if not type(keyring.get_keyring()).__module__.startswith(secure):
        raise RuntimeError("Configure a supported secure system keyring backend")
    service = "corps-oauth"
    if delete:
        if keyring.get_password(service, provider) is not None:
            keyring.delete_password(service, provider)
    elif value is not None:
        keyring.set_password(service, provider, json.dumps(value))
    else:
        stored = keyring.get_password(service, provider)
        return json.loads(stored) if stored else None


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


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manage a configured Corps OAuth public client")
    parser.add_argument("action", choices=("login", "logout", "status"))
    parser.add_argument("provider")
    parser.add_argument("--paste", action="store_true", help="Paste the full redirect URL from a browser")
    args = parser.parse_args(argv)
    try:
        if args.action == "login":
            config = oauth_config(args.provider)
            url, verifier, state = authorization_request(config)
            if args.paste:
                if not sys.stdin.isatty():
                    raise ValueError("Pasting an OAuth redirect needs an interactive terminal")
                print(url)
                code = callback_code(getpass.getpass("Paste the full redirect URL: ").strip(), config, state)
            else:
                code = wait_browser(config, url, state)
            record = exchange(config, grant_type="authorization_code", code=code,
                              code_verifier=verifier, redirect_uri=config["redirectUri"])
            credential(args.provider, value=record)
            print("OAuth sign-in saved in the current user's credential store.")
        elif args.action == "logout":
            credential(args.provider, delete=True)
            print("Local OAuth sign-in removed.")
        else:
            current = credential(args.provider)
            print("OAuth sign-in is saved." if current else "No OAuth sign-in is saved.")
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
