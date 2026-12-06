"""Observe native browser traffic after login without replaying requests."""

import time
from collections import deque
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, TextIO

from .browser import BrowserError, BrowserSession, origin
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

    def __init__(
        self,
        session: BrowserSession,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        defer_bodies: bool = False,
        *,
        max_pending_requests: int = MAX_PENDING_REQUESTS,
        max_capture_body_bytes: int = MAX_CAPTURE_BODY_BYTES,
        max_pending_body_bytes: int = MAX_PENDING_BODY_BYTES,
    ) -> None:
        """Initialize the request queue and discovery result without starting capture.

        Args:
            session: Browser session that supplies page origin and protocol events.
            max_entries: Maximum number of completed exchanges to retain.
            defer_bodies: Wait for drain before reading completed response bodies.
            max_pending_requests: Maximum number of requests awaiting completion.
            max_capture_body_bytes: Byte limit for an individual request or response body.
            max_pending_body_bytes: Combined byte limit for pending request bodies.
        """
        self.session = session
        self.connection = session._connection
        self.discovery = Discovery(max_entries)
        self.pending: dict[str, dict[str, Any]] = {}
        self.finished: deque[tuple[str, float, bool]] = deque()
        self.reading_finished = False
        self.body_failures = 0
        self.pending_bytes = 0
        self.defer_bodies = defer_bodies
        self.max_pending_requests = max_pending_requests
        self.max_capture_body_bytes = max_capture_body_bytes
        self.max_pending_body_bytes = max_pending_body_bytes

    def run(
        self,
        input_stream: TextIO | None = None,
        output_stream: TextIO | None = None,
        *,
        max_network_buffer_bytes: int = MAX_NETWORK_BUFFER_BYTES,
        capture_drain_seconds: float = CAPTURE_DRAIN_SECONDS,
    ) -> Discovery:
        """Capture until confirmation, briefly drain pending work and return discovery.

        Always remove the listener, clear in-flight storage and best-effort disable network
        events, including when the user cancels.

        Args:
            input_stream: Stream connected to an interactive terminal. Omit to
                use standard input.
            output_stream: Stream for the capture prompt. Omit to use standard error.
            max_network_buffer_bytes: Combined size of Chrome's network capture buffer.
            capture_drain_seconds: Time after confirmation during which a new
                drain pass can start. An in-progress pass can finish after it.

        Returns:
            Discovery results with sanitized entries and counts of omitted or failed captures.
        """
        self.connection.on_event = self.event
        try:
            self.connection.call(
                "Network.enable",
                {
                    "maxTotalBufferSize": max_network_buffer_bytes,
                    "maxResourceBufferSize": self.max_capture_body_bytes,
                    "maxPostDataSize": self.max_capture_body_bytes,
                },
            )
            self.session.wait_for_enter(
                "Capture started. Reload the page and browse the workflows to cover. Press Enter here to save the HAR and definitions. Ctrl+C cancels.",
                input_stream,
                output_stream,
                self.drain,
            )
            deadline = time.monotonic() + capture_drain_seconds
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

    def event(self, method: str, params: dict[str, Any]) -> None:
        """Pair browser events by request ID, keeping redirects and completions in order.

        Args:
            method: Chrome DevTools Protocol event name.
            params: Request ID and other event-specific fields supplied by Chrome.
        """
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

    def _record_request(self, identifier: str, params: dict[str, Any]) -> None:
        """Keep an eligible request within the queue limits, recording any prior redirect.

        Args:
            identifier: Chrome request ID, which can also identify a preceding redirect.
            params: Document URL, request data and optional redirect response.
        """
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
        request_limit_reached = len(self.pending) >= self.max_pending_requests
        body_limit_exceeded = body_size_bytes > self.max_capture_body_bytes or self.pending_bytes + body_size_bytes > self.max_pending_body_bytes
        capture_limit_reached = len(self.discovery.entries) >= self.discovery.max_entries
        if request_limit_reached or body_limit_exceeded or capture_limit_reached:
            self.discovery.omitted += 1
            return

        self.pending_bytes += body_size_bytes
        self.pending[identifier] = {
            "request": {"url": request.get("url"), "method": request.get("method"), "postData": {"text": post_data}},
            "response": {},
            "_started": params.get("timestamp", 0),
            "_bytes": body_size_bytes,
            "startedDateTime": datetime.fromtimestamp(params.get("wallTime", time.time()), timezone.utc).isoformat(),
        }

    def _record_response(
        self,
        identifier: str,
        params: dict[str, Any],
        *,
        http_versions: Mapping[str, str] = HTTP_VERSION_BY_BROWSER_PROTOCOL,
    ) -> None:
        """Attach the response metadata to its pending request.

        Args:
            identifier: Request ID already present in pending storage.
            params: Protocol event carrying response metadata.
            http_versions: HAR HTTP version strings keyed by Chrome protocol names.
        """
        response = params.get("response", {})
        http_version = http_versions.get(response.get("protocol"), "")
        self.pending[identifier]["request"]["httpVersion"] = http_version
        self.pending[identifier]["response"] = {
            "status": response.get("status", 0),
            "httpVersion": http_version,
            "content": {"mimeType": response.get("mimeType"), "size": response.get("encodedDataLength", 0)},
        }

    def drain(self) -> None:
        """Dispatch queued browser events, then retrieve bodies for completed requests."""
        self.connection.pump()
        self._consume_finished()

    def _consume_finished(self) -> None:
        """Keep completion order when Playwright dispatches another event during a body read."""
        if self.reading_finished:
            return
        self.reading_finished = True
        try:
            while self.finished:
                self._record_finished(*self.finished.popleft())
        finally:
            self.reading_finished = False

    def _record_finished(self, identifier: str, ended: float, failed: bool) -> None:
        """Record a completed exchange and release its pending request budget.

        Args:
            identifier: Request ID from the completion event.
            ended: Completion timestamp in seconds on Chrome's monotonic clock.
            failed: Whether Chrome reported a failed load.
        """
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

    def _read_body(self, identifier: str, content: dict[str, Any]) -> None:
        """Attach a bounded body or count the gap and keep response metadata.

        Args:
            identifier: Completed browser request whose body to retrieve.
            content: HAR content fields to update with text and optional encoding.
        """
        try:
            body = self.connection.call("Network.getResponseBody", {"requestId": identifier})
            body_text = body.get("body", "")
            if not isinstance(body_text, str) or len(body_text.encode()) > self.max_capture_body_bytes:
                raise ValueError()
            content["text"] = body_text
            if body.get("base64Encoded"):
                content["encoding"] = "base64"
        except Exception:
            self.body_failures += 1
