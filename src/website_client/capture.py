"""Observe native browser traffic after login without replaying requests."""

import time
from collections import deque
from datetime import datetime, timezone

from .browser import BrowserError, application_page_url, origin
from .discovery import DEFAULT_MAX_ENTRIES, MAX_CAPTURE_BODY_BYTES, Discovery

# Bound both the request count and retained body bytes while responses are in
# flight. The browser buffer is separate from Python's pending request storage.
MAX_PENDING_REQUESTS = 100
MAX_PENDING_BODY_BYTES = 8 * MAX_CAPTURE_BODY_BYTES
MAX_NETWORK_BUFFER_BYTES = 8 * MAX_CAPTURE_BODY_BYTES
CAPTURE_DRAIN_SECONDS = 1
HTTP_VERSION_BY_BROWSER_PROTOCOL = {
    "h2": "HTTP/2.0",
    "h3": "HTTP/3.0",
    "http/1.1": "HTTP/1.1",
    "http/1.0": "HTTP/1.0",
}


class NetworkCapture:
    """Pair browser events and retain bounded, sanitized discovery evidence."""

    def __init__(self, session, max_entries=DEFAULT_MAX_ENTRIES, defer_bodies=False, login_landing=None):
        """Initialize bounded pending-request storage and optionally defer body reads to drain."""
        self.session = session
        self.connection = session._connection
        landing = application_page_url(login_landing)
        login_start = application_page_url(session._url) if landing else None
        self.discovery = Discovery(max_entries, login_landing=landing, login_start=login_start)
        self.main_frame_id = None
        self.pending = {}
        self.finished = deque()
        self.reading_finished = False
        self.body_failures = 0
        self.pending_bytes = 0
        self.defer_bodies = defer_bodies

    def event(self, method, params):
        """Pair browser events, preserving redirect order and configured body-read timing."""
        identifier = params.get("requestId")
        if not isinstance(identifier, str):
            return

        if method == "Network.requestWillBeSent":
            self._record_request(identifier, params)
            return
        if method == "Network.responseReceived" and identifier in self.pending:
            self._record_response(identifier, params)
            return
        if method not in {"Network.loadingFinished", "Network.loadingFailed"} or identifier not in self.pending:
            return

        self.finished.append((identifier, params.get("timestamp", 0), method == "Network.loadingFailed"))
        # Read completed bodies before another navigation can evict them.
        # Playwright delivers this callback while servicing the browser.
        if not self.defer_bodies:
            self._consume_finished()

    def _record_request(self, identifier, params):
        """Retain an eligible request within budgets, recording its preceding redirect first."""
        try:
            if origin(params.get("documentURL")) != self.session._origin:
                return
        except BrowserError:
            return
        if params.get("type") not in {"Fetch", "XHR", "Document"}:
            return

        request = params.get("request", {})
        if identifier in self.pending:
            previous = self.pending.pop(identifier)
            self.pending_bytes -= previous.pop("_bytes", 0)
            redirect = params.get("redirectResponse", {})
            previous["response"] = {"status": redirect.get("status", 0), "content": {"mimeType": redirect.get("mimeType")}}
            self.discovery.add(previous)

        post_data = request.get("postData", "")
        body_size_bytes = len(post_data.encode()) if isinstance(post_data, str) else 0
        request_limit_reached = len(self.pending) >= MAX_PENDING_REQUESTS
        body_limit_exceeded = body_size_bytes > MAX_CAPTURE_BODY_BYTES or self.pending_bytes + body_size_bytes > MAX_PENDING_BODY_BYTES
        capture_limit_reached = len(self.discovery.entries) >= self.discovery.max_entries
        if request_limit_reached or body_limit_exceeded or capture_limit_reached:
            self.discovery.omitted += 1
            return

        self.pending_bytes += body_size_bytes
        self.pending[identifier] = {
            "request": {"url": request.get("url"), "method": request.get("method"), "postData": {"text": post_data}},
            "response": {},
            "applicationPage": application_page_url(params["documentURL"]) if self.main_frame_id and params.get("frameId") == self.main_frame_id else None,
            "_started": params.get("timestamp", 0),
            "_bytes": body_size_bytes,
            "startedDateTime": datetime.fromtimestamp(params.get("wallTime", time.time()), timezone.utc).isoformat(),
        }

    def _record_response(self, identifier, params):
        """Attach response metadata to its pending request without retrieving a body."""
        response = params.get("response", {})
        http_version = HTTP_VERSION_BY_BROWSER_PROTOCOL.get(response.get("protocol"), "")
        self.pending[identifier]["request"]["httpVersion"] = http_version
        self.pending[identifier]["response"] = {
            "status": response.get("status", 0),
            "httpVersion": http_version,
            "content": {"mimeType": response.get("mimeType"), "size": response.get("encodedDataLength", 0)},
        }

    def drain(self):
        """Dispatch queued browser events, then retrieve bodies for completed requests."""
        self.connection.pump()
        self._consume_finished()

    def _consume_finished(self):
        """Keep completion order when Playwright dispatches another event during a body read."""
        if self.reading_finished:
            return
        self.reading_finished = True
        try:
            while self.finished:
                self._record_finished(*self.finished.popleft())
        finally:
            self.reading_finished = False

    def _record_finished(self, identifier, ended, failed):
        """Record one completed exchange and release its pending request budget."""
        entry = self.pending.pop(identifier, None)
        if entry is None:
            return

        self.pending_bytes -= entry.pop("_bytes", 0)
        entry["time"] = max(0, (ended - entry.pop("_started", ended)) * 1000)
        content = entry.setdefault("response", {}).setdefault("content", {})
        content_type = content.get("mimeType", "") or ""
        if not failed and any(part in content_type for part in ("json", "yaml", "graphql")):
            self._read_body(identifier, content)
        if failed:
            self.discovery.capture_failures += 1
        self.discovery.add(entry)

    def _read_body(self, identifier, content):
        """Attach a bounded body or count the retrieval gap while retaining response metadata."""
        try:
            body = self.connection.call("Network.getResponseBody", {"requestId": identifier})
            body_text = body.get("body", "")
            if not isinstance(body_text, str) or len(body_text.encode()) > MAX_CAPTURE_BODY_BYTES:
                raise ValueError()
            content["text"] = body_text
            if body.get("base64Encoded"):
                content["encoding"] = "base64"
        except Exception:
            self.body_failures += 1

    def run(self, input_stream=None, output_stream=None):
        """Capture until confirmation, briefly drain pending work and return discovery.

        Always remove the listener, clear in-flight storage and best-effort disable network
        events, including when the user cancels.
        """
        self.connection.on_event = self.event
        try:
            if self.discovery.login_landing:
                self.main_frame_id = self.connection.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
            self.connection.call(
                "Network.enable",
                {
                    "maxTotalBufferSize": MAX_NETWORK_BUFFER_BYTES,
                    "maxResourceBufferSize": MAX_CAPTURE_BODY_BYTES,
                    "maxPostDataSize": MAX_CAPTURE_BODY_BYTES,
                },
            )
            self.session.wait_for_enter(
                "Capture started. Reload the page and browse the workflows to cover. Press Enter here to save the HAR and definitions. Ctrl+C cancels.",
                input_stream,
                output_stream,
                self.drain,
            )
            deadline = time.monotonic() + CAPTURE_DRAIN_SECONDS
            while time.monotonic() < deadline:
                self.drain()
                if not self.pending:
                    break
            self.discovery.omitted += len(self.pending)
            self.discovery.capture_failures += self.body_failures
            return self.discovery
        finally:
            self.connection.on_event = None
            self.pending.clear()
            self.finished.clear()
            try:
                self.connection.call("Network.disable")
            except Exception:
                pass
