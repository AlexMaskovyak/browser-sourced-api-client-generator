"""Observe native browser traffic after login without replaying requests."""

import time
from collections import deque
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Literal, NotRequired, TextIO, TypedDict, cast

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


class _BrowserRequest(TypedDict, total=False):
    """Chrome request fields used to start a pending capture entry."""

    url: str
    method: str
    postData: object


class _BrowserResponse(TypedDict, total=False):
    """Chrome response fields used by the recorder."""

    status: int
    mimeType: str
    protocol: str
    encodedDataLength: int | float


class _RequestEvent(TypedDict, total=False):
    """Fields read from Network.requestWillBeSent."""

    documentURL: str
    type: str
    request: _BrowserRequest
    redirectResponse: _BrowserResponse
    timestamp: float
    wallTime: float


class _ResponseEvent(TypedDict, total=False):
    """Fields read from Network.responseReceived."""

    response: _BrowserResponse


class _CapturedPostData(TypedDict):
    """Request body passed through to discovery for validation and sanitization."""

    text: object


class _CapturedContent(TypedDict, total=False):
    """Response media type, reported byte count, and optional body read by the recorder."""

    mimeType: str | None
    size: int | float
    text: str
    encoding: Literal["base64"]


class _CapturedResponse(TypedDict, total=False):
    """Response fields accumulated after the request starts."""

    status: int
    httpVersion: str
    content: _CapturedContent


class _CapturedRequest(TypedDict):
    """Request fields retained before discovery sanitizes the capture entry."""

    url: str | None
    method: str | None
    postData: _CapturedPostData
    httpVersion: NotRequired[str]


class _PendingCaptureEntry(TypedDict):
    """Pending request and any response fields received, with timing and body byte counts."""

    request: _CapturedRequest
    response: _CapturedResponse
    startedDateTime: str
    _started: NotRequired[float]
    _bytes: NotRequired[int]
    time: NotRequired[float]


class NetworkCapture:
    """Pair browser events and retain bounded, sanitized discovery evidence."""

    def __init__(
        self,
        session: BrowserSession,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        defer_bodies: bool = False,
    ) -> None:
        """Initialize the request queue and discovery result without starting capture.

        Args:
            session: Browser session that supplies page origin and protocol events.
            max_entries: Maximum sanitized HAR entries to retain, from 1 to 10,000.
                Defaults to 1,000 entries.
            defer_bodies: Wait for drain before reading completed response bodies.
        """
        self.session = session
        self.connection = session._connection
        self.discovery = Discovery(max_entries)
        self.pending: dict[str, _PendingCaptureEntry] = {}
        # The queue stores the request ID, completion time and failed-load flag.
        self.finished: deque[tuple[str, float, bool]] = deque()
        self.reading_finished = False
        self.body_failures = 0
        self.pending_bytes = 0
        self.defer_bodies = defer_bodies

    def run(self, input_stream: TextIO | None = None, output_stream: TextIO | None = None) -> Discovery:
        """Record traffic in an open browser until the user presses Enter, then drain queued events.

        Always remove the listener, clear in-flight storage and attempt to
        disable network events. User cancellation propagates after cleanup.

        Args:
            input_stream: Terminal input used to confirm capture. Omit to use standard input.
            output_stream: Destination for the capture prompt. Omit to use standard error.

        Returns:
            The recorder's Discovery. Its entries list contains sanitized HTTP
            Archive (HAR) entries and is empty if no traffic was retained.
            Its endpoints mapping uses (origin, path, HTTP method, operation
            name) tuples of strings as keys. The operation name is empty if no
            GraphQL operation was identified. Each value contains an observation
            count, parameter names, and response summaries keyed by status code
            string. The integer omitted count includes pending requests after the
            last drain pass. The integer capture_failures count includes failed
            loads and unreadable response bodies.
        """
        self.connection.on_event = self.event
        try:
            self._enable_network_events()
            self.session.wait_for_enter(
                "Capture started. Reload the page and browse the workflows to cover. Press Enter here to save the HAR and definitions. Ctrl+C cancels.",
                input_stream,
                output_stream,
                self.drain,
            )
            self._drain_after_confirmation()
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

    def _enable_network_events(self, *, network_buffer_bytes: int = MAX_NETWORK_BUFFER_BYTES, body_limit_bytes: int = MAX_CAPTURE_BODY_BYTES) -> None:
        """Start Chrome network events and set its response and request-body buffers.

        Args:
            network_buffer_bytes: Total network buffer size in Chrome.
            body_limit_bytes: Chrome's per-resource buffer and request body size.
        """
        self.connection.call(
            "Network.enable",
            {
                "maxTotalBufferSize": network_buffer_bytes,
                "maxResourceBufferSize": body_limit_bytes,
                "maxPostDataSize": body_limit_bytes,
            },
        )

    def _drain_after_confirmation(self, *, drain_window_seconds: float = CAPTURE_DRAIN_SECONDS) -> None:
        """Drain after Enter until the pending queue is empty or the window closes.

        Args:
            drain_window_seconds: Time in which another drain pass can start.
        """
        # A drain pass started before the deadline can finish after it.
        deadline = time.monotonic() + drain_window_seconds
        while time.monotonic() < deadline:
            self.drain()
            if not self.pending:
                break

    def event(self, method: str, params: dict[str, Any]) -> None:
        """Pair browser events by request ID, keeping redirects and completions in order.

        Args:
            method: Chrome DevTools Protocol event name.
            params: Chrome event data. Ignore events without a string requestId.
        """
        identifier = params.get("requestId")
        if not isinstance(identifier, str):
            return

        if method == "Network.requestWillBeSent":
            self._record_request(identifier, cast(_RequestEvent, params))
            return
        if identifier not in self.pending:
            return
        if method == "Network.responseReceived":
            self._record_response(identifier, cast(_ResponseEvent, params))
            return
        if method not in {"Network.loadingFinished", "Network.loadingFailed"}:
            return

        self.finished.append((identifier, params.get("timestamp", 0), method == "Network.loadingFailed"))
        # Read completed bodies before another navigation can evict them.
        # Playwright delivers this callback while servicing the browser.
        if not self.defer_bodies:
            self._consume_finished()

    def _record_request(
        self,
        identifier: str,
        params: _RequestEvent,
        *,
        pending_request_limit: int = MAX_PENDING_REQUESTS,
        body_limit_bytes: int = MAX_CAPTURE_BODY_BYTES,
        pending_body_limit_bytes: int = MAX_PENDING_BODY_BYTES,
    ) -> None:
        """Keep an eligible request within the queue limits, recording any prior redirect.

        Args:
            identifier: Chrome request ID, which can also identify a preceding redirect.
            params: Raw Chrome request event. Read documentURL, type, request
                and the optional redirectResponse and timing fields.
            pending_request_limit: Number of unfinished requests allowed.
            body_limit_bytes: UTF-8 byte limit for one request body.
            pending_body_limit_bytes: Combined UTF-8 byte limit for unfinished requests.
        """
        try:
            document_origin = origin(params.get("documentURL"))
        except BrowserError:
            return
        if document_origin != self.session._origin:
            return
        if params.get("type") not in {"Fetch", "XHR", "Document"}:
            return

        request = params.get("request", {})
        if identifier in self.pending:
            self._record_redirect(identifier, params.get("redirectResponse", {}))

        post_data = request.get("postData", "")
        body_size_bytes = len(post_data.encode()) if isinstance(post_data, str) else 0
        request_limit_reached = len(self.pending) >= pending_request_limit
        body_limit_exceeded = body_size_bytes > body_limit_bytes or self.pending_bytes + body_size_bytes > pending_body_limit_bytes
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

    def _record_redirect(self, identifier: str, response: _BrowserResponse) -> None:
        """Record the redirect request and response before reusing the request ID.

        Args:
            identifier: Request ID still present in the pending queue.
            response: Redirect response metadata. Missing status becomes 0 and missing media type becomes None.
        """
        previous = self.pending.pop(identifier)
        self.pending_bytes -= previous.pop("_bytes", 0)
        previous["response"] = {"status": response.get("status", 0), "content": {"mimeType": response.get("mimeType")}}
        self.discovery.add(previous)

    def _record_response(self, identifier: str, params: _ResponseEvent, *, http_versions: Mapping[str, str] = HTTP_VERSION_BY_BROWSER_PROTOCOL) -> None:
        """Attach the response metadata to its pending request.

        Args:
            identifier: Request ID already present in pending storage.
            params: Raw Chrome event. Its response mapping supplies protocol,
                status, MIME type and encoded byte count.
            http_versions: HAR version strings keyed by Chrome protocol name.
        """
        response = params.get("response", {})
        http_version = http_versions.get(response.get("protocol", ""), "")
        self.pending[identifier]["request"]["httpVersion"] = http_version
        self.pending[identifier]["response"] = {
            "status": response.get("status", 0),
            "httpVersion": http_version,
            "content": {"mimeType": response.get("mimeType"), "size": response.get("encodedDataLength", 0)},
        }

    def drain(self) -> None:
        """Pump browser events and process any completions still in the queue."""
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
        """Release pending storage and record the finished request with any response fields.

        Skip unknown request IDs. Failed loads retain available metadata and count as capture failures.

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

    def _read_body(self, identifier: str, content: _CapturedContent, *, body_limit_bytes: int = MAX_CAPTURE_BODY_BYTES) -> None:
        """Attach a bounded body or count the gap and keep response metadata.

        Args:
            identifier: Completed browser request whose body to retrieve.
            content: Response content mapping to update with a text string and
                an encoding of base64 when Chrome reports base64 data.
            body_limit_bytes: Maximum UTF-8 bytes in the returned body string.
        """
        try:
            body = self.connection.call("Network.getResponseBody", {"requestId": identifier})
            body_text = body.get("body", "")
            if not isinstance(body_text, str) or len(body_text.encode()) > body_limit_bytes:
                raise ValueError()
            content["text"] = body_text
            if body.get("base64Encoded"):
                content["encoding"] = "base64"
        except Exception:
            self.body_failures += 1
