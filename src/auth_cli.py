"""Command-line entry point for Corps OAuth sign-in."""

import argparse
import getpass
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

from _runtime.auth.credential_store import credential
from _runtime.auth.oauth import authorization_request, callback_code, exchange, oauth_config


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
