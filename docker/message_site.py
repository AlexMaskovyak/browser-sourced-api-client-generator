"""Local HTTPS message backend with password and verification-code sign-in."""

import gzip
import json
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, urlsplit

from fixture_site import SITE_PAGES, Site, SiteRequestHandler


class MessageRequestHandler(SiteRequestHandler):
    def redirect(self, path, cookie=None):
        """Issue the parent-domain session cookie through the actual HTTPS login response."""
        if cookie and cookie.startswith("session=") and self.site.parent_domain_cookie:
            cookie += "; Domain=fixture.test"
        super().redirect(path, cookie)

    @property
    def authenticated(self):
        """Return whether the cookie is valid and fixture sessions remain enabled."""
        return self.site.sessions_active and super().authenticated

    def do_POST(self):
        """Allow only login and verification forms; return JSON 404 for other writes."""
        if self.path in {"/login", "/mfa"}:
            super().do_POST()
        else:
            self.send_json({"error": "Not found"}, 404)

    def do_GET(self, *, site_pages: Path = SITE_PAGES) -> None:
        """Dispatch message reads, dashboard assets and sign-in pages for the fixture.

        Args:
            site_pages: Directory holding the synthetic website's HTML and scripts.
        """
        target = urlsplit(self.path)
        if target.path == self.site.message_path:
            message_id = parse_qs(target.query).get(self.site.query_parameter, [None])[0]
            self.serve_message(message_id)
        elif target.path == "/app":
            self.serve_dashboard(site_pages=site_pages)
        elif target.path in {"/login", "/mfa"}:
            self.send_html((site_pages / f"{target.path[1:]}.html").read_text())
        elif target.path == "/assets/messages.js":
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript")
            self.end_headers()
            self.wfile.write((site_pages / "messages.js").read_bytes())
        elif target.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        else:
            self.send_json({"error": "Not found"}, 404)

    def serve_dashboard(self, *, site_pages: Path = SITE_PAGES) -> None:
        """Serve and count an authenticated dashboard view, or redirect to sign-in.

        Args:
            site_pages: Directory holding the synthetic website's HTML and scripts.
        """
        if self.authenticated:
            self.site.counts["app"] += 1
            dashboard = Template((site_pages / "dashboard.html").read_text())
            html = dashboard.substitute(query_parameter=self.site.query_parameter, message_path=self.site.message_path)
            self.send_html(html)
        else:
            self.redirect("/login")

    def serve_message(self, message_id: str | None) -> None:
        """Record every message attempt and return its data, 401 or 404 as appropriate.

        Args:
            message_id: Lookup key from the query string, or None when the request omits it.
        """
        if not self.authenticated:
            status, body = 401, {"error": "Sign-in required"}
        elif message_id not in self.site.messages:
            status, body = 404, {"error": "Unknown message"}
        else:
            status, body = 200, dict(self.site.messages[message_id])

        wire_body = json.dumps(body).encode()
        content_encoding = "identity"
        if self.site.gzip_json:
            wire_body = gzip.compress(wire_body)
            content_encoding = "gzip"
        self.site.message_requests.append(
            {
                "method": "GET",
                "path": self.path,
                "authenticated": self.authenticated,
                "status": status,
                "body": body.copy(),
                "content_encoding": content_encoding,
                "wire_body": wire_body,
            }
        )
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(wire_body)))
        if self.site.gzip_json:
            self.send_header("Content-Encoding", content_encoding)
        self.end_headers()
        self.wfile.write(wire_body)


class MessageSite(Site):
    message_path = "/message"

    """Provide fresh message records and revocable sessions for each test."""

    def __init__(self, root, *, query_parameter="message_id", gzip_json=False, parent_domain_cookie=False):
        """Seed two messages and a request log before starting the revocable-session fixture."""
        self.messages = {
            "m1": {"id": "m1", "subject": "First fixture message"},
            "m2": {"id": "m2", "subject": "Second fixture message"},
        }
        self.sessions_active = True
        self.query_parameter = query_parameter
        self.gzip_json = gzip_json
        self.parent_domain_cookie = parent_domain_cookie
        self.message_requests = []
        super().__init__(root, handler=MessageRequestHandler)
        if parent_domain_cookie:
            self.url = f"https://app.fixture.test:{self.server.server_port}/app"
