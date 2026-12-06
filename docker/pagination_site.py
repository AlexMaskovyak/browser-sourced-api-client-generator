"""Serve two message pages behind the existing password and MFA fixture."""

import copy
import json
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fixture_site import SITE_PAGES, Site
from message_site import MessageRequestHandler, MessageSite


class PaginationRequestHandler(MessageRequestHandler):
    def do_GET(self, *, site_pages: Path = SITE_PAGES) -> None:
        """Serve the paginated read and its ordinary browser script without publishing a schema.

        Args:
            site_pages: Directory holding the synthetic website's HTML and scripts.
        """
        target = urlsplit(self.path)
        if target.path == "/messages":
            self.serve_messages(parse_qs(target.query, keep_blank_values=True))
            return
        if target.path == "/assets/pagination.js":
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript")
            self.end_headers()
            self.wfile.write((site_pages / "pagination.js").read_bytes())
            return
        super().do_GET(site_pages=site_pages)

    def serve_dashboard(self, *, site_pages: Path = SITE_PAGES) -> None:
        """Show the two-page dashboard only after both sign-in steps succeed.

        Args:
            site_pages: Directory holding the synthetic website's HTML and scripts.
        """
        if not self.authenticated:
            self.redirect("/login")
            return
        self.site.counts["app"] += 1
        self.send_html((site_pages / "pagination.html").read_text())

    def serve_messages(self, query):
        """Record each actual request and return a page, invalid-cursor error or authentication error."""
        if not self.authenticated:
            status, body = 401, {"error": "Sign-in required"}
        elif not query:
            status, body = 200, self.page_from_offset(0)
        elif set(query) == {"cursor"} and len(query["cursor"]) == 1 and query["cursor"][0] in self.site.cursor_offsets:
            status, body = 200, self.page_from_offset(self.site.cursor_offsets[query["cursor"][0]])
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

    def page_from_offset(self, offset):
        """Slice the backend collection and issue an opaque cursor for the next unread offset."""
        next_offset = offset + self.site.page_size
        cursor = None
        if next_offset < len(self.site.records):
            cursor = self.site.cursor_prefix + secrets.token_urlsafe(24)
            self.site.cursor_offsets = {cursor: next_offset}
        return {"items": self.site.records[offset:next_offset], "next_cursor": cursor}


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
        self.page_size = 3
        self.cursor_prefix = "c_"
        self.replace_records("Browser observation")
        Site.__init__(self, root, handler=PaginationRequestHandler)

    def replace_records(self, label):
        """Replace the ordered backend records and invalidate every previously issued cursor."""
        dataset = secrets.token_hex(4)
        names = ("amber", "birch", "cedar", "dahlia", "elm", "fern")
        self.records = [
            {
                "id": f"{dataset}-{index:02d}-{name}",
                "subject": f"{label} {name}",
                "sender": {"name": f"{label} sender {name}", "address": f"{name}@example.test"},
            }
            for index, name in enumerate(names, start=1)
        ]
        self.cursor_offsets = {}

    def save_requests(self, path):
        """Preserve synthetic request and response evidence without login credentials."""
        path.write_text(json.dumps(self.page_requests, indent=2) + "\n")
