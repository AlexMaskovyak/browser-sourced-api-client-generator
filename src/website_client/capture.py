"""Observe native browser traffic after login without replaying requests."""

from datetime import datetime, timezone
import time

from .browser import BrowserError, origin
from .discovery import DEFAULT_MAX_ENTRIES, Discovery, MAX_CAPTURE_BODY_BYTES

# Bound both the request count and retained body bytes while responses are in
# flight. The browser buffer is separate from Python's pending request storage.
MAX_PENDING_REQUESTS = 100
MAX_PENDING_BODY_BYTES = 8 * MAX_CAPTURE_BODY_BYTES
MAX_NETWORK_BUFFER_BYTES = 8 * MAX_CAPTURE_BODY_BYTES
CAPTURE_DRAIN_SECONDS = 1


class NetworkCapture:
    def __init__(self, session, max_entries=DEFAULT_MAX_ENTRIES, defer_bodies=False):
        """Initialize bounded pending-request storage and optionally defer body reads to drain."""
        self.session = session
        self.connection = session._connection
        self.discovery = Discovery(max_entries)
        self.pending = {}
        self.finished = []
        self.body_failures = 0
        self.pending_bytes = 0
        self.defer_bodies = defer_bodies

    def event(self, method, params):
        """Pair browser request, response and completion events without replaying traffic.

        Track allowed resource types from the website document origin, enforce pending
        budgets and record redirects before their request IDs are reused.
        """
        identifier = params.get("requestId")
        if not isinstance(identifier, str): return
        if method == "Network.requestWillBeSent":
            try:
                if origin(params.get("documentURL")) != self.session._origin: return
            except BrowserError: return
            if params.get("type") not in {"Fetch", "XHR", "Document"}: return
            request = params.get("request", {})
            if identifier in self.pending:
                previous = self.pending.pop(identifier)
                self.pending_bytes -= previous.pop("_bytes", 0)
                redirect = params.get("redirectResponse", {})
                previous["response"] = {"status": redirect.get("status", 0), "content": {"mimeType": redirect.get("mimeType")}}
                self.discovery.add(previous)
            post = request.get("postData", "")
            size = len(post.encode()) if isinstance(post, str) else 0
            request_limit_reached = len(self.pending) >= MAX_PENDING_REQUESTS
            body_limit_exceeded = (
                size > MAX_CAPTURE_BODY_BYTES
                or self.pending_bytes + size > MAX_PENDING_BODY_BYTES
            )
            capture_limit_reached = len(self.discovery.entries) >= self.discovery.max_entries
            if request_limit_reached or body_limit_exceeded or capture_limit_reached:
                self.discovery.omitted += 1
                return
            self.pending_bytes += size
            self.pending[identifier] = {"request": {"url": request.get("url"), "method": request.get("method"),
                "postData": {"text": post}}, "response": {}, "_started": params.get("timestamp", 0), "_bytes": size,
                "startedDateTime": datetime.fromtimestamp(params.get("wallTime", time.time()), timezone.utc).isoformat()}
        elif method == "Network.responseReceived" and identifier in self.pending:
            response = params.get("response", {})
            protocol = {"h2": "HTTP/2.0", "h3": "HTTP/3.0", "http/1.1": "HTTP/1.1", "http/1.0": "HTTP/1.0"}.get(response.get("protocol"), "")
            self.pending[identifier]["request"]["httpVersion"] = protocol
            self.pending[identifier]["response"] = {"status": response.get("status", 0),
                "httpVersion": protocol,
                "content": {"mimeType": response.get("mimeType"), "size": response.get("encodedDataLength", 0)}}
        elif method in {"Network.loadingFinished", "Network.loadingFailed"} and identifier in self.pending:
            self.finished.append((identifier, params.get("timestamp", 0), method == "Network.loadingFailed"))
            # Read completed bodies before another navigation can evict them.
            # Playwright delivers this callback while servicing the browser.
            if not self.defer_bodies:
                self._consume_finished()

    def drain(self):
        """Dispatch queued browser events, then retrieve bodies for completed requests."""
        self.connection.pump()
        self._consume_finished()

    def _consume_finished(self):
        """Remove completed requests, fetch bounded supported bodies and record sanitized entries.

        Body retrieval failures retain response metadata and increment a separate failure
        count; failed network loads are recorded without attempting body retrieval.
        """
        completed, self.finished = self.finished, []
        for identifier, ended, failed in completed:
            entry = self.pending.pop(identifier, None)
            if entry is None: continue
            self.pending_bytes -= entry.pop("_bytes", 0)
            entry["time"] = max(0, (ended - entry.pop("_started", ended)) * 1000)
            content = entry.setdefault("response", {}).setdefault("content", {})
            content_type = content.get("mimeType", "") or ""
            if not failed and any(part in content_type for part in ("json", "yaml", "graphql")):
                try:
                    body = self.connection.call("Network.getResponseBody", {"requestId": identifier})
                    text = body.get("body", "")
                    if not isinstance(text, str) or len(text.encode()) > MAX_CAPTURE_BODY_BYTES: raise ValueError()
                    content["text"] = text
                    if body.get("base64Encoded"): content["encoding"] = "base64"
                except Exception: self.body_failures += 1
            if failed: self.discovery.capture_failures += 1
            self.discovery.add(entry)

    def run(self, input_stream=None, output_stream=None):
        """Capture until terminal confirmation, briefly drain pending work and return discovery.

        Always remove the listener, clear in-flight storage and best-effort disable network
        events, including when the user cancels.
        """
        self.connection.on_event = self.event
        try:
            self.connection.call("Network.enable", {"maxTotalBufferSize": MAX_NETWORK_BUFFER_BYTES, "maxResourceBufferSize": MAX_CAPTURE_BODY_BYTES, "maxPostDataSize": MAX_CAPTURE_BODY_BYTES})
            self.session.wait_for_enter(
                "Capture started. Reload the page and browse the workflows to cover. "
                "Press Enter here to save the HAR and definitions. Ctrl+C cancels.",
                input_stream, output_stream, self.drain)
            deadline = time.monotonic() + CAPTURE_DRAIN_SECONDS
            while time.monotonic() < deadline:
                self.drain()
                if not self.pending: break
            self.discovery.omitted += len(self.pending)
            self.discovery.capture_failures += self.body_failures
            return self.discovery
        finally:
            self.connection.on_event = None
            self.pending.clear()
            self.finished.clear()
            try: self.connection.call("Network.disable")
            except Exception: pass
