"""Send a typed endpoint request and its optional PDF download through a signed-in browser."""

import base64
import json
import re
import time
import uuid
from collections.abc import Collection, Iterable, Mapping
from os import PathLike
from pathlib import Path
from typing import Literal, Self
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import httpx
from graphql import Source, get_operation_ast, parse
from graphql.language import Lexer, TokenKind

from .browser import AttachedBrowserSession, BrowserError, BrowserSession, origin
from .http_response import decoded_response
from .native_page_read import NativePageRead
from .session_handoff import BrowserSessionHandoff as BrowserSessionHandoff  # noqa: F401

BYTES_PER_MEBIBYTE = 1024 * 1024
# Bound the memory used by one endpoint call, independently in each direction.
MAX_REQUEST_BODY_BYTES = 8 * BYTES_PER_MEBIBYTE
MAX_RESPONSE_BODY_BYTES = 8 * BYTES_PER_MEBIBYTE

# Base64 represents each group of up to three bytes with four ASCII characters.
# Check its exact maximum before decoding, then enforce the decoded byte limit.
MAX_BASE64_RESPONSE_CHARACTERS = 4 * ((MAX_RESPONSE_BODY_BYTES + 2) // 3)

# Cached session headers have a separate, smaller budget than endpoint bodies.
MAX_SESSION_HEADER_VALUE_BYTES = 16 * 1024
MAX_SESSION_HEADER_NAME_CHARACTERS = 128
MAX_SESSION_HEADERS = 32
# This bounds the endpoint request; manual sign-in itself has no time limit.
REQUEST_TIMEOUT_SECONDS = 30
BROWSER_EVENT_POLL_SECONDS = 0.1
MAX_GRAPHQL_TOKENS = 20_000

DEFAULT_HEADERS = {
    "apollographql-client-name",
    "authorization",
    "x-csrf-token",
    "x-xsrf-token",
    "csrf-token",
    "xsrf-token",
}
MANAGED_HEADERS = {
    "host",
    "cookie",
    "content-length",
    "connection",
    "accept-encoding",
    "user-agent",
    "origin",
    "referer",
    "transfer-encoding",
}


PAGE_MANAGED_HEADERS = MANAGED_HEADERS | {
    "accept-charset",
    "accept-language",
    "access-control-request-headers",
    "access-control-request-method",
    "cookie2",
    "date",
    "dnt",
    "expect",
    "keep-alive",
    "set-cookie",
    "te",
    "trailer",
    "upgrade",
    "via",
}


def canonical(url):
    """Normalize a browser URL for exact request and redirect comparisons."""
    parsed = urlsplit(str(url))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, ""))


class BrowserLoginTransport(httpx.BaseTransport):
    """Send a generated operation through a temporary signed-in browser session.

    Reads use normal fetch in the validated signed-in document. Confirmed writes
    retain their separate request path. Observe only selected session headers at
    the exact API origin. Cookies and
    browser-managed headers remain under browser control. Normal construction
    owns login and browser cleanup; for_session borrows an existing browser.
    attach observes one existing Chrome tab and owns only its detach-only connection.
    A PDF operation can also fetch its selected file once after a successful query.
    The transport never retries or follows redirects.
    """

    def __init__(
        self,
        endpoint: str,
        method: str,
        login_url: str | None = None,
        browser: str = "chrome",
        browser_path: str | PathLike[str] | None = None,
        session_headers: Iterable[str] = (),
        *,
        download_url: str | None = None,
        operation_kind: Literal["http", "query", "mutation"] | None = None,
        default_headers: Collection[str] = DEFAULT_HEADERS,
        max_session_headers: int = MAX_SESSION_HEADERS,
    ) -> None:
        """Validate endpoint/login origins and selected headers without launching a browser.

        A supplied download URL permits a single GET of that exact file after the
        endpoint succeeds. Shared sessions keep their original one-request scope.
        operation_kind accepts "http", "query", "mutation" or None. Known SDK
        metadata takes precedence over body detection. None detects safe HTTP
        methods and bounded GraphQL documents; it adds no cross-origin permission.

        Args:
            endpoint: HTTPS API address whose origin may receive requests.
            method: HTTP method allowed for the first request.
            login_url: HTTPS sign-in page. Omit to open the endpoint itself.
            browser: Chrome or Chromium executable to find when no path is supplied.
            browser_path: Optional absolute path to the browser executable.
            session_headers: Additional application header names to observe and allow.
            download_url: Optional exact HTTPS address permitted for a subsequent PDF GET.
            operation_kind: Known request kind, or None to infer it from the HTTP method and body.
            default_headers: Header names the browser transport can observe by default.
            max_session_headers: Maximum number of browser session headers to retain.
        """
        self._validate_operation_kind(operation_kind)
        self._operation_kind = operation_kind
        self._origin = origin(endpoint)
        self._login_url = login_url or endpoint
        self._login_origin = origin(self._login_url)
        if download_url is not None and origin(download_url) != self._origin:
            raise BrowserError("The selected PDF must be on the API origin.")
        self._next_request = (method.upper(), None)
        self._after_success = ("GET", str(httpx.URL(download_url))) if download_url is not None else None
        self._browser_name = browser
        self._browser_path = browser_path
        self._allowed_headers = set(default_headers)

        for name in session_headers:
            self._validate_session_header_name(name)
            self._allowed_headers.add(name.lower())
        if len(self._allowed_headers) > max_session_headers:
            raise BrowserError("Too many selected session headers.")

        self._headers = {}
        self._session = None
        self._owns_session = True
        self._attached = False
        self._read_from_page = False
        self._endpoint = str(httpx.URL(endpoint))
        self._request_connection = None
        self._target = None
        self._page_read_object = None
        self._page_read_source = None

    def __repr__(self):
        """Return a fixed description without exposing endpoint or observed credential values."""
        return "<BrowserLoginTransport temporary; credentials not exported>"

    @classmethod
    def attach(cls, endpoint: str, method: str, *, login_url: str, profile_directory: str | PathLike[str], read_from_page: bool = False) -> Self:
        """Observe one existing Chrome tab before sending one generated read.

        Chrome must publish DevToolsActivePort in the supplied absolute user-data
        directory and approve the connection. Exactly one existing HTTPS tab must
        match login_url's origin. Perform the website's native read after this
        method returns to observe selected application headers. Closing this
        transport detaches only; user-owned tabs and Chrome remain open.

        read_from_page=True instead observes the application's own GET refresh,
        without retaining headers or issuing a generated fetch. It accepts one
        parameterless GraphQL query and requires an exact fresh network match.

        Args:
            endpoint: HTTPS API address whose origin may receive requests.
            method: HTTP method allowed for the read.
            login_url: HTTPS website whose origin matches the existing Chrome tab.
            profile_directory: Absolute Chrome user-data directory containing DevToolsActivePort.
            read_from_page: Observe the website's own matching request after a page refresh.
        """
        transport = cls(endpoint, method, login_url=login_url)
        transport._attached = True
        if type(read_from_page) is not bool:
            raise BrowserError("read_from_page must be a boolean.")
        transport._read_from_page = read_from_page
        try:
            transport._session = AttachedBrowserSession(login_url, profile_directory, None if read_from_page else transport._observe)
            transport._session.__enter__()
            return transport
        except BaseException:
            transport.close()
            raise

    @classmethod
    def for_session(
        cls,
        session: BrowserSession,
        endpoint: str,
        method: str,
        headers: Mapping[str, str] | None = None,
        *,
        operation_kind: Literal["http", "query", "mutation"] | None = None,
        managed_headers: Collection[str] = MANAGED_HEADERS,
    ) -> Self:
        """Send one scoped request without taking ownership of an open session.

        operation_kind accepts "http", "query", "mutation" or None, matching the
        constructor. None detects operation syntax; the browser still enforces CORS.

        Args:
            session: Open signed-in browser session to borrow.
            endpoint: HTTPS API address whose origin may receive requests.
            method: HTTP method allowed for the single request.
            headers: Observed application headers the request can use.
            operation_kind: Known request kind, or None to infer it from the HTTP method and body.
            managed_headers: Lowercase header names reserved by the browser transport.
        """
        selected = {}
        for name, value in (headers or {}).items():
            if not isinstance(name, str):
                raise BrowserError("Choose a valid additional session-header name.")
            if name.lower() in managed_headers or name.lower().startswith("sec-"):
                continue
            selected[name] = value
        transport = cls(
            endpoint,
            method,
            login_url=session._url,
            session_headers=tuple(selected),
            operation_kind=operation_kind,
        )
        transport._session = session
        transport._owns_session = False
        transport._observe(
            "Network.requestWillBeSent",
            {
                "documentURL": session._url,
                "request": {"url": endpoint, "headers": selected},
            },
        )
        return transport

    @staticmethod
    def _validate_operation_kind(value: object) -> None:
        """Reject unsupported kind values without including caller data in diagnostics.

        Args:
            value: Unvalidated kind supplied by a caller or an HTTPX request extension.
        """
        if value is not None and (type(value) is not str or value not in {"http", "query", "mutation"}):
            raise BrowserError('Operation kind must be "http", "query", "mutation" or None.')

    @staticmethod
    def _validate_session_header_name(name):
        """Reject malformed or browser-managed header names before observing credentials."""
        valid_name = isinstance(name, str) and len(name) <= MAX_SESSION_HEADER_NAME_CHARACTERS and re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", name)
        if not valid_name or name.lower() in MANAGED_HEADERS or name.lower().startswith("sec-"):
            raise BrowserError("Choose a valid additional session-header name.")

    def _observe(self, method, params):
        """Keep selected API headers in memory; ignore bodies and other origins."""
        if method != "Network.requestWillBeSent":
            return

        try:
            request = params["request"]
            if origin(request["url"]) != self._origin:
                return
            if origin(params["documentURL"]) not in {
                self._login_origin,
                self._origin,
            }:
                return

            for name, value in request.get("headers", {}).items():
                if name.lower() not in self._allowed_headers:
                    continue
                if not isinstance(value, str):
                    continue
                if len(value.encode()) > MAX_SESSION_HEADER_VALUE_BYTES:
                    continue
                if "\r" in value or "\n" in value:
                    continue
                self._headers[name.lower()] = value
        except Exception:
            # Malformed events and unrelated sign-in pages are not auth inputs.
            return

    def __enter__(self, *, browser_event_poll_seconds: float = BROWSER_EVENT_POLL_SECONDS) -> Self:
        """Open login once, allowing both ExitStack and HTTPX to enter the adapter.

        Args:
            browser_event_poll_seconds: Time in seconds between checks for pending browser events.
        """
        # The CLI and HTTPX both enter this transport. They share one login.
        if self._session is not None:
            return self
        if self._attached:
            raise BrowserError("This Chrome attachment is closed. Create a new explicit attachment before reading.")

        try:
            self._session = BrowserSession(
                self._login_url,
                self._browser_name,
                self._browser_path,
                on_event=self._observe,
            )
            self._session.__enter__()
            self._session.confirm_login(
                prompt=(
                    "Log in in the browser, including verification codes. "
                    "Open the application page, then press Enter here to run "
                    "the endpoint. Ctrl+C cancels."
                )
            )
            self._session._connection.pump(timeout=browser_event_poll_seconds)
            return self
        except BaseException:
            self.close()
            raise

    def _validate_request(self, request):
        """Check the next permitted method and URL before reading the request body."""
        url = str(request.url)
        permitted = self._next_request in {(request.method, None), (request.method, url)}
        if self._session is None or not permitted or origin(url) != self._origin:
            raise BrowserError("This browser session permits one request per configured step. Check the request method and destination.")

        request_body_bytes = request.read()
        if len(request_body_bytes) > MAX_REQUEST_BODY_BYTES:
            raise BrowserError("The request exceeds the 8 MiB browser transport limit.")
        return request_body_bytes

    def _is_page_read(self, request: httpx.Request, request_body_bytes: bytes, *, max_graphql_tokens: int = MAX_GRAPHQL_TOKENS) -> bool:
        """Use known http/query/mutation metadata, or bounded syntax detection, and reject unclassified GraphQL.

        Args:
            request: Validated HTTPX request with its method and any declared operation kind.
            request_body_bytes: Raw request body from which a GraphQL operation may be selected.
            max_graphql_tokens: Maximum GraphQL tokens to inspect when classifying a request.
        """
        extension_kind = request.extensions.get("website_client_operation_kind")
        self._validate_operation_kind(extension_kind)
        declared = self._operation_kind or extension_kind
        if declared == "http":
            return request.method in {"GET", "HEAD", "OPTIONS"}
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            if declared == "mutation":
                raise BrowserError("GraphQL mutations require POST.")
            return True
        if request.method != "POST":
            return False
        try:
            payload = json.loads(request_body_bytes)
        except Exception:
            if declared is not None:
                raise BrowserError("The declared GraphQL operation has no valid request document.") from None
            return False
        text = payload.get("query") if isinstance(payload, dict) else None
        if not isinstance(text, str):
            if declared is not None:
                raise BrowserError("The declared GraphQL operation has no valid request document.")
            return False
        executable_prefix = self._graphql_prefix(text)
        known_graphql = declared is not None or "operationName" in payload or executable_prefix
        try:
            document = parse(text, max_tokens=max_graphql_tokens)
        except Exception:
            if known_graphql:
                raise BrowserError("The GraphQL operation is invalid or exceeds its parsing limit.") from None
            return False
        operations = [part for part in document.definitions if part.kind == "operation_definition"]
        if not operations and not known_graphql:
            return False
        selected = get_operation_ast(document, payload.get("operationName"))
        if selected is None or selected.operation.value not in {"query", "mutation"}:
            raise BrowserError("The GraphQL request must select one supported query or mutation.")
        selected_name = selected.name.value if selected.name is not None else None
        operation_names = [part.name.value if part.name is not None else None for part in operations]
        if operation_names.count(selected_name) != 1:
            raise BrowserError("The GraphQL request must select one supported query or mutation.")
        if declared is not None and declared != selected.operation.value:
            raise BrowserError("The GraphQL request does not match its declared operation kind.")
        return selected.operation.value == "query"

    def _graphql_prefix(self, text: str) -> bool:
        """Recognize executable syntax before bounded parsing without reclassifying ordinary REST search text.

        Args:
            text: Potential GraphQL document from the HTTP request body.
        """
        try:
            token = Lexer(Source(text)).advance()
            return token.kind is TokenKind.BRACE_L or (
                token.kind is TokenKind.NAME and token.value in {"query", "mutation", "subscription", "fragment"} and "{" in text
            )
        except Exception:
            return False

    def _fetch_page_read(
        self,
        request: httpx.Request,
        request_body_bytes: bytes,
        *,
        max_response_body_bytes: int = MAX_RESPONSE_BODY_BYTES,
        max_base64_response_characters: int = MAX_BASE64_RESPONSE_CHARACTERS,
        request_timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
    ) -> httpx.Response:
        """Send a normal isolated-world fetch tied to the validated signed-in document.

        Args:
            request: HTTPX request to send from the signed-in document.
            request_body_bytes: Raw HTTP body to pass to the page fetch.
            max_response_body_bytes: Maximum permitted response body size in bytes.
            max_base64_response_characters: Maximum number of characters in the encoded response body.
            request_timeout_seconds: Timeout for an HTTP request in seconds.
        """
        try:
            self._pin_page_read_document()
            self._page_read_call(
                "start",
                {
                    "url": str(request.url),
                    "method": request.method,
                    "headers": self._page_read_headers(request),
                    "body": base64.b64encode(request_body_bytes).decode() if request_body_bytes else None,
                    "timeoutMilliseconds": request_timeout_seconds * 1000,
                    "maxResponseBytes": max_response_body_bytes,
                },
            )
            return self._wait_for_page_read(
                request,
                request_timeout_seconds=request_timeout_seconds,
                max_response_body_bytes=max_response_body_bytes,
                max_base64_response_characters=max_base64_response_characters,
            )
        finally:
            self._close_page_read()

    def _pin_page_read_document(self) -> None:
        """Validate the current frame and pin an isolated object before supplying any request headers."""
        connection = self._session._connection
        frame = connection.call("Page.getFrameTree")["frameTree"]["frame"]
        address = urlsplit(frame["url"])
        if origin(urlunsplit(address._replace(fragment=""))) != self._login_origin:
            raise BrowserError("The signed-in page changed origin. Confirm the application page before reading.")
        world = connection.call("Page.createIsolatedWorld", {"frameId": frame["id"], "worldName": "website-client-read-" + uuid.uuid4().hex})
        self._page_read_source = Path(__file__).with_name("browser_fetch.js").read_text()
        evaluation = connection.call(
            "Runtime.callFunctionOn",
            {
                "functionDeclaration": self._page_read_source,
                "executionContextId": world["executionContextId"],
                "arguments": [{"value": "create"}],
                "returnByValue": False,
            },
        )
        # A remote object belongs to this document; navigation invalidates it
        # instead of reusing a numeric context ID for a replacement page.
        self._page_read_object = evaluation.get("result", {}).get("objectId")
        if not isinstance(self._page_read_object, str) or "exceptionDetails" in evaluation:
            raise BrowserError("The browser could not prepare the page read.")
        context = self._page_read_call("context")
        if not isinstance(context, dict) or origin(context.get("origin")) != self._login_origin:
            raise BrowserError("The signed-in page changed origin. Confirm the application page before reading.")

    def _wait_for_page_read(
        self,
        request: httpx.Request,
        *,
        browser_event_poll_seconds: float = BROWSER_EVENT_POLL_SECONDS,
        request_timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        max_response_body_bytes: int = MAX_RESPONSE_BODY_BYTES,
        max_base64_response_characters: int = MAX_BASE64_RESPONSE_CHARACTERS,
    ) -> httpx.Response:
        """Poll the pinned fetch within its deadline while preserving cancellation and browser events.

        Args:
            request: Original HTTPX request to associate with the returned response.
            browser_event_poll_seconds: Time in seconds between checks for pending browser events.
            request_timeout_seconds: Timeout for an HTTP request in seconds.
            max_response_body_bytes: Maximum permitted response body size in bytes.
            max_base64_response_characters: Maximum number of characters in the encoded response body.
        """
        deadline = time.monotonic() + request_timeout_seconds
        while time.monotonic() < deadline:
            self._session._check()
            result = self._page_read_call("poll")
            if not isinstance(result, dict):
                raise BrowserError("The browser page read returned an invalid result.")
            if result.get("error") == "response_too_large":
                raise BrowserError("Browser response exceeds the 8 MiB limit.")
            if result.get("error"):
                raise BrowserError("The browser page read was blocked or failed. No fallback request was sent.")
            if not result.get("pending"):
                return self._page_read_response(
                    request,
                    result,
                    max_response_body_bytes=max_response_body_bytes,
                    max_base64_response_characters=max_base64_response_characters,
                )
            self._session._connection.pump(timeout=browser_event_poll_seconds)
        raise BrowserError("Browser endpoint request timed out. No automatic retry occurred.")

    def _close_page_read(self) -> None:
        """Abort any unfinished read and release its isolated reference, including after navigation."""
        if self._page_read_object is not None:
            try:
                self._page_read_call("cancel")
            except Exception:
                pass
            try:
                self._session._connection.call("Runtime.releaseObject", {"objectId": self._page_read_object})
            except Exception:
                pass
        self._page_read_object = self._page_read_source = None

    def _page_read_call(self, method: Literal["start", "context", "poll", "cancel"], argument: dict[str, object] | None = None) -> object:
        """Invoke only the pinned isolated object; navigation invalidates its remote reference.

        Args:
            method: Read helper action to run in the pinned document.
            argument: Optional fetch settings for the requested action.
        """
        options = {
            "objectId": self._page_read_object,
            "functionDeclaration": self._page_read_source,
            "arguments": [{"value": method}],
            "returnByValue": True,
        }
        if argument is not None:
            options["arguments"].append({"value": argument})
        result = self._session._connection.call("Runtime.callFunctionOn", options)
        if "exceptionDetails" in result:
            raise BrowserError("The browser page read was interrupted. No automatic retry occurred.")
        return result.get("result", {}).get("value")

    def _page_read_headers(self, request: httpx.Request, *, page_managed_headers: Collection[str] = PAGE_MANAGED_HEADERS) -> dict[str, str]:
        """Pass approved application headers while leaving browser identity and credentials policy native.

        Args:
            request: HTTPX request whose application headers can override observed headers.
            page_managed_headers: Lowercase header names the page sets or rejects itself.
        """
        headers = {**self._headers, **dict(request.headers)}
        return {name: value for name, value in headers.items() if name.lower() not in page_managed_headers and not name.lower().startswith(("sec-", "proxy-"))}

    def _page_read_response(
        self,
        request: httpx.Request,
        result: Mapping[str, object],
        *,
        max_base64_response_characters: int = MAX_BASE64_RESPONSE_CHARACTERS,
        max_response_body_bytes: int = MAX_RESPONSE_BODY_BYTES,
    ) -> httpx.Response:
        """Decode a bounded browser response without exposing hidden CORS headers or decoding twice.

        Args:
            request: Original HTTPX request to associate with the returned response.
            result: JSON returned by the isolated browser fetch, before validation.
            max_base64_response_characters: Maximum number of characters in the encoded response body.
            max_response_body_bytes: Maximum permitted response body size in bytes.
        """
        status = result.get("status")
        encoded = result.get("body")
        headers = result.get("headers")
        if type(status) is not int or not 100 <= status <= 599 or type(encoded) is not str or type(headers) is not list:
            raise BrowserError("The browser page read returned an invalid result.")
        if len(encoded) > max_base64_response_characters:
            raise BrowserError("Encoded browser response exceeds its size limit.")
        body = base64.b64decode(encoded, validate=True)
        if len(body) > max_response_body_bytes:
            raise BrowserError("Browser response exceeds the 8 MiB limit.")
        if any(type(pair) is not list or len(pair) != 2 or any(type(value) is not str for value in pair) for pair in headers):
            raise BrowserError("The browser page read returned invalid response headers.")
        return decoded_response(request, status, [{"name": name, "value": value} for name, value in headers], body)

    def _collect_paused_request(self, method, event):
        """Handle intercepted request/response events without throwing inside Playwright callbacks.

        Reject redirects and repeated sends. Save callback failures for the synchronous
        caller after navigation unwinds, then abort the intercepted request."""
        if method != "Fetch.requestPaused":
            return
        try:
            if canonical(event["request"]["url"]) != canonical(self._active_request.url):
                self._request_connection.call(
                    "Fetch.failRequest",
                    {
                        "requestId": event["requestId"],
                        "errorReason": "BlockedByClient",
                    },
                )
                raise BrowserError("Browser request redirects are blocked.")
            if "responseStatusCode" in event:
                self._response = self._finish_response(self._active_request, event)
            else:
                if self._sent:
                    raise BrowserError("A second browser request was blocked; no automatic retry is allowed.")
                self._sent = True
                self._continue_request(self._active_request, event, self._active_body)
        except BaseException as error:
            # Keep exceptions out of Playwright's event dispatcher. The calling
            # command receives them after navigation unwinds.
            self._failure = error
            try:
                self._request_connection.call(
                    "Fetch.failRequest",
                    {
                        "requestId": event["requestId"],
                        "errorReason": "Aborted",
                    },
                )
            except Exception:
                pass

    def _open_request_target(self):
        """Playwright owns the separate tab and its CDP connection."""
        self._target = self._session._context.new_page()
        self._request_connection = self._session.connection_for(self._target)
        self._request_connection.on_event = self._collect_paused_request
        self._request_connection.call(
            "Fetch.enable",
            {
                "patterns": [
                    {"urlPattern": "*", "requestStage": "Request"},
                    {"urlPattern": "*", "requestStage": "Response"},
                ]
            },
        )

    def _request_headers(self, request, event):
        """Combine native browser headers with scoped session and typed request headers.

        Keep browser identity/cookies under browser control. Supply application origin
        and referrer for writes; ignore caller overrides of managed and sec-* headers."""
        headers = {name.lower(): value for name, value in event["request"].get("headers", {}).items() if name.lower() not in {"content-length", "content-type"}}
        headers.update(self._headers)

        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            application = urlsplit(self._login_url)
            headers["origin"] = urlunsplit((application.scheme, application.netloc, "", "", ""))
            headers["referer"] = urlunsplit(
                (
                    application.scheme,
                    application.netloc,
                    application.path or "/",
                    "",
                    "",
                )
            )

        for name, value in request.headers.items():
            if name.lower() in MANAGED_HEADERS:
                continue
            if name.lower().startswith("sec-"):
                continue
            headers[name] = value

        return [{"name": name, "value": value} for name, value in headers.items()]

    def _continue_request(self, request, event, request_body_bytes):
        """Replace the intercepted navigation with the typed method, headers and exact body bytes."""
        parameters = {
            "requestId": event["requestId"],
            "method": request.method,
            "headers": self._request_headers(request, event),
            "interceptResponse": True,
        }
        if request_body_bytes or request.method not in {"GET", "HEAD"}:
            parameters["postData"] = base64.b64encode(request_body_bytes).decode()
        self._request_connection.call("Fetch.continueRequest", parameters)

    def _read_response_body(self, request, event):
        """Read decoded response bytes with separate encoded and decoded size limits.

        HEAD, redirects and bodyless status codes need no body retrieval. Reject oversized
        base64 text before allocating its decoded form."""
        status_code = int(event["responseStatusCode"])
        no_body = request.method == "HEAD" or status_code in {204, 304} or 300 <= status_code < 400
        if no_body:
            return b""

        response = self._request_connection.call(
            "Fetch.getResponseBody",
            {"requestId": event["requestId"]},
        )
        raw_body = response.get("body", "")
        if response.get("base64Encoded"):
            if len(raw_body) > MAX_BASE64_RESPONSE_CHARACTERS:
                raise BrowserError("Encoded browser response exceeds its size limit.")
            response_body_bytes = base64.b64decode(raw_body, validate=True)
        else:
            response_body_bytes = raw_body.encode()

        if len(response_body_bytes) > MAX_RESPONSE_BODY_BYTES:
            raise BrowserError("Browser response exceeds the 8 MiB limit.")
        return response_body_bytes

    def _finish_response(self, request, event):
        """Read the API response, abort document rendering and construct an HTTPX response.

        Chrome has already decompressed its body, so strip wire encoding/length headers
        to prevent HTTPX from decoding it twice."""
        response_body_bytes = self._read_response_body(request, event)

        # Read the API bytes without rendering the response as a webpage.
        self._request_connection.call(
            "Fetch.failRequest",
            {"requestId": event["requestId"], "errorReason": "Aborted"},
        )

        return decoded_response(request, int(event["responseStatusCode"]), event.get("responseHeaders", []), response_body_bytes)

    def _wait_for_response(self):
        """Pump browser events until a response, cancellation, callback failure or timeout."""
        deadline_seconds = time.monotonic() + REQUEST_TIMEOUT_SECONDS
        while time.monotonic() < deadline_seconds:
            self._session._check()
            if self._failure is not None:
                raise self._failure
            if self._response is not None:
                return self._response
            self._request_connection.pump(timeout=BROWSER_EVENT_POLL_SECONDS)
        raise BrowserError("Browser endpoint request timed out. Check the service before retrying.")

    def handle_request(
        self,
        request: httpx.Request,
        *,
        max_response_body_bytes: int = MAX_RESPONSE_BODY_BYTES,
        request_timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        max_base64_response_characters: int = MAX_BASE64_RESPONSE_CHARACTERS,
    ) -> httpx.Response:
        """Send one scoped read from its signed-in page or preserve the confirmed write path.

        Reads use normal Fetch/CORS policy without a navigation fallback. Aborted
        navigation can be expected after response capture; the intercepted result or
        recorded failure is authoritative. Always close the request tab afterward.

        Args:
            request: HTTPX request to check against the transport's permitted method, origin and operation.
            max_response_body_bytes: Maximum permitted response body size in bytes.
            request_timeout_seconds: Timeout for an HTTP request in seconds.
            max_base64_response_characters: Maximum number of characters in a browser fetch response.
        """
        request_body_bytes = self._validate_request(request)
        self._next_request = None
        self._session._check()

        self._active_request = request
        self._active_body = request_body_bytes
        self._response = self._failure = None
        self._sent = False
        try:
            if self._read_from_page:
                if not self._matches_native_endpoint(request, request_body_bytes):
                    raise BrowserError("Application-owned reads require the exact configured endpoint.")
                if not self._is_page_read(request, request_body_bytes):
                    raise BrowserError("Application-owned reads permit parameterless GraphQL queries only.")
                page_read = NativePageRead(self._session, request, request_body_bytes, self._login_origin, request_timeout_seconds, max_response_body_bytes)
                return page_read.read()
            if self._is_page_read(request, request_body_bytes):
                response = self._fetch_page_read(
                    request,
                    request_body_bytes,
                    request_timeout_seconds=request_timeout_seconds,
                    max_response_body_bytes=max_response_body_bytes,
                    max_base64_response_characters=max_base64_response_characters,
                )
                if response.is_success:
                    self._next_request = self._after_success
                self._after_success = None
                return response
            if self._attached:
                raise BrowserError("An attached Chrome transport permits reads only. No write or navigation was sent.")
            self._open_request_target()
            try:
                self._target.goto(
                    canonical(request.url),
                    wait_until="commit",
                    timeout=request_timeout_seconds * 1000,
                )
            except Exception:
                # Aborting the intercepted response intentionally cancels page
                # navigation. A captured result or failure remains authoritative.
                if self._response is None and self._failure is None:
                    raise
            response = self._wait_for_response()
            if response.is_success:
                self._next_request = self._after_success
            self._after_success = None
            return response
        except (BrowserError, KeyboardInterrupt):
            raise
        except Exception:
            raise BrowserError("Browser endpoint request failed. It may have succeeded; " "check the service before retrying.") from None
        finally:
            self._close_request_target()

    def _matches_native_endpoint(self, request: httpx.Request, body: bytes) -> bool:
        """Permit only the generated operationName routing addition to the configured endpoint.

        Args:
            request: HTTPX request whose URL must match the configured endpoint.
            body: Raw GraphQL body used to verify the optional operationName query parameter.
        """
        if str(request.url) == self._endpoint:
            return True
        configured = urlsplit(self._endpoint)
        generated = urlsplit(str(request.url))
        if configured._replace(query="") != generated._replace(query=""):
            return False
        try:
            operation_name = json.loads(body).get("operationName")
        except (ValueError, AttributeError):
            return False
        if not isinstance(operation_name, str) or not operation_name:
            return False
        configured_query = parse_qsl(configured.query, keep_blank_values=True)
        generated_query = parse_qsl(generated.query, keep_blank_values=True)
        if any(name == "operationName" for name, _ in configured_query):
            return False
        routing = [(name, value) for name, value in generated_query if name == "operationName"]
        other_parameters = [(name, value) for name, value in generated_query if name != "operationName"]
        return routing == [("operationName", operation_name)] and other_parameters == configured_query

    def _close_request_target(self):
        """Release the per-request CDP connection and tab, clearing body and result references."""
        if self._request_connection:
            try:
                self._request_connection.close()
            except Exception:
                # Browser closure can disconnect the socket before cleanup.
                pass
            self._request_connection = None

        if self._target:
            try:
                self._target.close()
            except Exception:
                pass
            self._target = None
        self._active_request = self._active_body = self._response = self._failure = None

    def close(self):
        """Clear observed credentials and close only browser sessions owned by this transport."""
        try:
            self._close_request_target()
            if self._session and self._owns_session:
                if self._session._connection:
                    self._session._connection.on_event = None
                self._session.close()
        finally:
            self._session = None
            self._headers.clear()

    def __exit__(self, *_args):
        """Clear transport state and close its owned resources on context exit."""
        self.close()
