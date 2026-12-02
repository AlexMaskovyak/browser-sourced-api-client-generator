"""Return one fresh response sent by the attached application's own GET refresh."""

import base64
import json
import time
from typing import Any, NotRequired, TypedDict
from urllib.parse import urlsplit, urlunsplit

import httpx
from graphql import get_operation_ast, parse

from .browser import AttachedBrowserSession, BrowserError, origin
from .http_response import decoded_response


class _PageFrame(TypedDict):
    """The selected Chrome document and its current navigation."""

    id: str
    url: str
    loaderId: NotRequired[str]


class NativePageRead:
    """Observe one selected document without reading or supplying application credentials."""

    def __init__(
        self,
        session: AttachedBrowserSession,
        request: httpx.Request,
        body: bytes,
        login_origin: tuple[str, int],
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> None:
        """Validate the generated parameterless query and stage bounded observation state.

        Args:
            session: Attached browser session whose current document owns the read.
            request: Generated HTTP request identifying the exact API operation.
            body: JSON bytes for the parameterless GraphQL query.
            login_origin: Lowercase HTTPS hostname and effective port allowed for the page.
            timeout_seconds: Maximum time to wait for the page's matching response, in seconds.
            max_response_bytes: Maximum size of the decoded response body, in bytes.
        """
        try:
            payload = json.loads(body)
            document = parse(payload["query"], max_tokens=20_000)
            selected = get_operation_ast(document, payload.get("operationName"))
            if request.method != "POST" or payload.get("variables", {}) != {} or selected is None or selected.variable_definitions:
                raise ValueError()
            if selected.operation.value != "query":
                raise ValueError()
        except Exception:
            raise BrowserError("Application-owned reads require a parameterless GraphQL query.") from None
        self.session = session
        self.connection = session._connection
        self.request = request
        self.payload = payload
        self.login_origin = login_origin
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self.request_id = None
        self.request_loader = None
        self.response = None
        self.finished = False
        self.failure = None
        self.frame_id = None
        self.expects_response_info = False
        self.received_response_info = False

    def read(self) -> httpx.Response:
        """Subscribe before GET navigation and return only the new document's completed response."""
        frame = self._frame()
        self.frame_id = frame["id"]
        document_url = frame["url"]
        deadline = time.monotonic() + self.timeout_seconds
        previous_listener = self.connection.on_event
        self.connection.on_event = self._observe
        try:
            navigation = self.connection.call("Page.navigate", {"url": document_url, "frameId": self.frame_id})
            loader_id = navigation.get("loaderId")
            if navigation.get("errorText") or not loader_id or navigation.get("frameId") != self.frame_id:
                raise BrowserError("The application view could not refresh with GET. No fallback request was sent.")
            while time.monotonic() < deadline:
                self.session._check()
                current_frame = self._frame()
                if current_frame.get("loaderId") != loader_id:
                    raise BrowserError("The application view changed during the read. No automatic retry occurred.")
                if self.request_id is not None and self.request_loader != loader_id:
                    raise BrowserError("The observed request did not belong to the refreshed application view.")
                if self.failure is not None:
                    raise self.failure
                response_info_complete = not self.expects_response_info or self.received_response_info
                if self.finished and response_info_complete:
                    return self._response()
                self.connection.pump(timeout=0.1)
            raise BrowserError("No matching fresh application request completed within 30 seconds. Open the correct view and attach again.")
        finally:
            self.connection.on_event = previous_listener
            self.payload = self.response = None

    def _frame(self) -> _PageFrame:
        """Check the selected main frame's live HTTPS origin without reading page content."""
        frame = self.connection.call("Page.getFrameTree")["frameTree"]["frame"]
        address = urlsplit(frame["url"])
        if origin(urlunsplit(address._replace(fragment=""))) != self.login_origin:
            raise BrowserError("The application view changed origin. Open the correct HTTPS view and attach again.")
        if self.frame_id is not None and frame["id"] != self.frame_id:
            raise BrowserError("The selected application frame changed during the read.")
        return frame

    def _observe(self, method: str, event: dict[str, Any]) -> None:
        """Keep only matching network metadata and surface callback failures to the caller.

        Args:
            method: Chrome DevTools Protocol event name.
            event: Network event fields from Chrome.
        """
        try:
            if method == "Network.requestWillBeSent":
                self._observe_request(event)
                return
            if self.request_id is None or event.get("requestId") != self.request_id:
                return
            if method == "Network.requestServedFromCache":
                raise BrowserError("The application returned a cached response, not a fresh backend read.")
            if method == "Network.loadingFailed":
                raise BrowserError("The matching application request failed. No automatic retry occurred.")
            if method == "Network.responseReceivedExtraInfo":
                self.received_response_info = True
                if not 200 <= event.get("statusCode", 0) < 300:
                    raise BrowserError("The matching response used cache revalidation or an unsuccessful HTTP status.")
            if method == "Network.responseReceived":
                self.expects_response_info = event.get("hasExtraInfo", False)
                response = event["response"]
                if response.get("url") != str(self.request.url):
                    raise BrowserError("The matching application response redirected or changed endpoint.")
                if any(response.get(flag) for flag in ("fromDiskCache", "fromServiceWorker", "fromPrefetchCache")):
                    raise BrowserError("The application returned a cached or service-worker response, not a fresh backend read.")
                if type(response.get("status")) not in {int, float} or not 200 <= response["status"] < 300:
                    raise BrowserError("The matching application response did not have a successful HTTP status.")
                content_headers = {name: value for name, value in response.get("headers", {}).items() if name.lower() == "content-type"}
                self.response = {"status": int(response["status"]), "headers": content_headers}
            if method == "Network.loadingFinished":
                if event.get("encodedDataLength", 0) > self.max_response_bytes:
                    raise BrowserError("Browser response exceeds the 8 MiB limit.")
                self.finished = True
        except BrowserError as error:
            self.failure = error
        except Exception:
            self.failure = BrowserError("The application returned invalid network response metadata.")

    def _observe_request(self, event: dict[str, Any]) -> None:
        """Match full request content without retaining any application headers.

        Args:
            event: Chrome request event with the URL, method, document and POST data.
        """
        if self.request_id is not None:
            if event.get("requestId") == self.request_id:
                raise BrowserError("The matching application request redirected or repeated. No automatic retry occurred.")
            return
        request = event.get("request", {})
        if event.get("frameId") != self.frame_id or request.get("url") != str(self.request.url) or request.get("method") != self.request.method:
            return
        body = request.get("postData")
        if not isinstance(body, str) or len(body.encode()) > 8 * 1024 * 1024:
            return
        try:
            actual_payload = json.loads(body)
        except (ValueError, TypeError):
            return
        expected_body = json.dumps(self.payload, sort_keys=True, separators=(",", ":"))
        actual_body = json.dumps(actual_payload, sort_keys=True, separators=(",", ":"))
        if actual_body != expected_body or "redirectResponse" in event:
            return
        self.request_id = event["requestId"]
        self.request_loader = event.get("loaderId")

    def _response(self) -> httpx.Response:
        """Read bounded decoded response bytes only after the matched network request finishes."""
        if self.response is None:
            raise BrowserError("The matching application response did not complete successfully.")
        result = self.connection.call("Network.getResponseBody", {"requestId": self.request_id})
        raw_body = result.get("body")
        if not isinstance(raw_body, str):
            raise BrowserError("The matching application response has an invalid body.")
        max_encoded_characters = 4 * ((self.max_response_bytes + 2) // 3)
        if len(raw_body) > max_encoded_characters:
            raise BrowserError("Encoded browser response exceeds its size limit.")
        body = base64.b64decode(raw_body, validate=True) if result.get("base64Encoded") else raw_body.encode()
        if len(body) > self.max_response_bytes:
            raise BrowserError("Browser response exceeds the 8 MiB limit.")
        headers = [{"name": name, "value": value} for name, value in self.response["headers"].items()]
        return decoded_response(self.request, self.response["status"], headers, body)
