"""Serve two message pages behind the existing password and MFA fixture."""

import copy
import json
import secrets
from urllib.parse import parse_qs, urlsplit

from fixture_site import SITE_PAGES, Site
from message_site import MessageRequestHandler, MessageSite


class PaginationRequestHandler(MessageRequestHandler):
    def do_GET(self):
        """Serve the paginated read and its ordinary browser script without publishing a schema."""
        target = urlsplit(self.path)
        if target.path == "/messages":
            self.serve_messages(parse_qs(target.query, keep_blank_values=True))
            return
        if target.path == "/assets/pagination.js":
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript")
            self.end_headers()
            self.wfile.write((SITE_PAGES / "pagination.js").read_bytes())
            return
        super().do_GET()

    def serve_dashboard(self):
        """Show the two-page dashboard only after both sign-in steps succeed."""
        if not self.authenticated:
            self.redirect("/login")
            return
        self.site.counts["app"] += 1
        self.send_html((SITE_PAGES / "pagination.html").read_text())

    def serve_messages(self, query):
        """Record each actual request and return a page, invalid-cursor error or authentication error."""
        if not self.authenticated:
            status, body = 401, {"error": "Sign-in required"}
        elif not query:
            status, body = 200, self.site.pages[0]
        elif query == {"cursor": [self.site.pages[0]["next_cursor"]]}:
            status, body = 200, self.site.pages[1]
        else:
            status, body = 400, {"error": "Unknown cursor"}

        body = copy.deepcopy(body)
        self.site.page_requests.append(
            {
                "method": "GET",
                "path": self.path,
                "authenticated": self.authenticated,
                "status": status,
                "body": body,
                "fetch_mode": self.headers.get("Sec-Fetch-Mode"),
                "referer": self.headers.get("Referer"),
            }
        )
        self.send_json(body, status)


class PaginationSite(MessageSite):
    def __init__(self, root):
        """Start an isolated two-page site with inherited password, MFA and revocable sessions."""
        self.sessions_active = True
        self.parent_domain_cookie = False
        self.gzip_json = False
        self.query_parameter = "message_id"
        self.messages = {}
        self.message_requests = []
        self.page_requests = []
        self.replace_pages("Browser observation")
        Site.__init__(self, root, handler=PaginationRequestHandler)

    def replace_pages(self, label):
        """Replace both records and invalidate all previous opaque continuation cursors."""
        cursor = "c_" + secrets.token_urlsafe(24)
        self.pages = [
            {
                "items": [{"id": "m1", "subject": f"{label} first", "sender": {"name": f"{label} sender one", "address": "one@example.test"}}],
                "next_cursor": cursor,
            },
            {
                "items": [{"id": "m2", "subject": f"{label} second", "sender": {"name": f"{label} sender two", "address": "two@example.test"}}],
                "next_cursor": None,
            },
        ]

    def save_requests(self, path):
        """Preserve synthetic request and response evidence without login credentials."""
        path.write_text(json.dumps(self.page_requests, indent=2) + "\n")
