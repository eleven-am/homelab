"""A fake isis over HTTPS: the SDK's ``FakeIssuer`` plus the OIDC endpoints the admin UI uses."""

import base64
import hashlib
import json
import secrets
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from isis_sdk.testing import FakeIssuer

ISSUER = FakeIssuer(url="https://isis.test")
signed_in: dict = {}
discovery_agents: list[str] = []  # User-Agent of every discovery and key request
_challenges: dict[str, str] = {}


def serve() -> None:
    """Serve isis on port 443 in the background, with the certificate the proxy trusts."""
    server = ThreadingHTTPServer(("0.0.0.0", 443), _Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/t/cert.pem", "/t/key.pem")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        if url.path == "/oauth2/authorize":
            return self._authorize(query)
        if url.path == "/oauth2/userinfo":
            return self._send(200, json.dumps(signed_in).encode())
        if url.path.startswith("/.well-known/"):
            discovery_agents.append(self.headers.get("User-Agent", ""))
        response = ISSUER.fetcher()(ISSUER.url + url.path)
        self._send(response.status, response.body)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        form = {name: values[0] for name, values in parse_qs(raw).items()}
        verifier = form.get("code_verifier", "").encode()
        given = base64.urlsafe_b64encode(hashlib.sha256(verifier).digest()).decode().rstrip("=")
        if _challenges.pop(form.get("code"), None) != given:
            return self._send(400, b'{"error":"invalid_grant"}')
        token = {"access_token": secrets.token_urlsafe(24), "token_type": "Bearer", "expires_in": 300}
        self._send(200, json.dumps(token).encode())

    def _authorize(self, query: dict) -> None:
        if query.get("code_challenge_method") != "S256":
            return self._send(400, b"PKCE required")
        code = secrets.token_urlsafe(16)
        _challenges[code] = query["code_challenge"]
        location = query["redirect_uri"] + "?" + urlencode({"code": code, "state": query["state"]})
        self._send(302, b"", [("Location", location)])

    def _send(self, status: int, body: bytes, headers: list | None = None) -> None:
        self.send_response(status)
        for name, value in [("Content-Type", "application/json"), *(headers or [])]:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
