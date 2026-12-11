#!/usr/bin/env python3
"""One-time Google OAuth for the Kitchen Companion calendar write side.

Run on the Pi:  python3 google_auth.py
It prints a sign-in URL and listens on http://127.0.0.1:8765 for the redirect.
Open the URL in a browser ON THE PI (via Pi Connect screen sharing), sign in,
approve, and the token is saved to ~/.config/kitchen-companion/google-token.json
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

CFG_DIR = os.path.expanduser("~/.config/kitchen-companion")
CLIENT_FILE = os.path.join(CFG_DIR, "google-client.json")
TOKEN_FILE = os.path.join(CFG_DIR, "google-token.json")
SCOPE = "https://www.googleapis.com/auth/calendar.events"
REDIRECT = "http://127.0.0.1:8765"
PORT = 8765

code_holder = {}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if "code" in qs:
            code_holder["code"] = qs["code"][0]
            body = (b"<html><body style='background:#111;color:#fff;"
                    b"font-family:sans-serif;text-align:center;padding-top:80px'>"
                    b"<h2>Kitchen Companion is connected.</h2>"
                    b"<p>You can close this tab and go back to the terminal.</p>"
                    b"</body></html>")
        else:
            body = b"<html><body>No code received. Try the sign-in again.</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    if not os.path.exists(CLIENT_FILE):
        print(f"Missing {CLIENT_FILE}")
        print("Create an OAuth client (Desktop app) in Google Cloud Console,")
        print("download its JSON, and save it at that path first.")
        return 1
    with open(CLIENT_FILE) as f:
        creds = json.load(f)
    cfg = creds.get("installed") or creds.get("web") or {}
    client_id = cfg.get("client_id")
    client_secret = cfg.get("client_secret")
    if not client_id or not client_secret:
        print("The client JSON does not look like an OAuth client file.")
        return 1
    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
    }
    url = ("https://accounts.google.com/o/oauth2/v2/auth?" +
           urllib.parse.urlencode(params))
    print("\nOpen this URL in the Pi's browser (Pi Connect screen), sign in")
    print("with the Google account that owns the shared calendar, and approve:\n")
    print(url)
    print(f"\nWaiting for the sign-in to finish on port {PORT} ...")
    server = HTTPServer(("127.0.0.1", PORT), Handler)
    while "code" not in code_holder:
        server.handle_request()
    server.server_close()
    data = urllib.parse.urlencode({
        "code": code_holder["code"],
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": REDIRECT,
        "grant_type": "authorization_code",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data)
    with urllib.request.urlopen(req, timeout=30) as resp:
        token = json.loads(resp.read().decode())
    if "refresh_token" not in token:
        print("No refresh token returned. Revoke the app's access at")
        print("myaccount.google.com/permissions and run this again.")
        return 1
    token["_client_id"] = client_id
    token["_client_secret"] = client_secret
    with open(TOKEN_FILE, "w") as f:
        json.dump(token, f)
    os.chmod(TOKEN_FILE, 0o600)
    print(f"\nSaved token to {TOKEN_FILE} (mode 600). Calendar write is ready.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
