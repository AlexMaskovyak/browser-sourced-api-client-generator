"""Hand one authenticated GraphQL read from an open Chrome tab to Python HTTP."""

import json
import ssl
from urllib.parse import urlsplit, urlunsplit

import httpx
from graphql import GraphQLError, get_operation_ast, parse

from .browser import AttachedBrowserSession, BrowserError, BrowserSession, application_page_url, origin
from .http_response import decoded_response
from .native_page_read import NativePageRead

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
TIMEOUT_SECONDS = 30
MAX_VIEW_QUERY_BYTES = 64 * 1024
MAX_VIEW_QUERIES = 80

HTTP_MANAGED_HEADERS = {
    "accept-encoding",
    "connection",
    "content-length",
    "host",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


class BrowserSessionHandoff(httpx.BaseTransport):
    """Send a single captured query over HTTPS independently of Chrome."""

    @classmethod
    def capture(cls, *, endpoint, login_url, profile_directory, body):
        """Observe the matching signed-in request and detach before returning."""
        origin(endpoint)
        if not isinstance(body, bytes) or not 0 < len(body) <= MAX_BODY_BYTES:
            raise BrowserError("Supply the bounded JSON body of the generated GraphQL query.")
        request = httpx.Request("POST", endpoint, content=body)
        with AttachedBrowserSession(login_url, profile_directory, None) as session:
            headers = _capture_headers(session, request, origin(login_url))
        return cls(request.url, body, headers)

    def __init__(self, endpoint, body, headers):
        """Hold one approved request and the transient headers it needs."""
        self._endpoint = endpoint
        self._body = body
        self._headers = headers

    def handle_request(self, request):
        """Consume the matching request and send it with verified TLS and no redirects."""
        if self._headers is None:
            raise BrowserError("Capture a new session handoff before sending another request.")
        if request.method != "POST" or request.url != self._endpoint or request.content != self._body:
            raise BrowserError("The request does not match the captured GraphQL query.")
        headers = self._headers
        self.close()

        with httpx.Client(verify=ssl.create_default_context(), trust_env=False, timeout=TIMEOUT_SECONDS) as client:
            with client.stream("POST", self._endpoint, headers=headers, content=request.content, follow_redirects=False) as response:
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(body) + len(chunk) > MAX_BODY_BYTES:
                        raise BrowserError("HTTP response exceeds the 8 MiB limit.")
                    body.extend(chunk)
                response_headers = [{"name": name, "value": value} for name, value in response.headers.multi_items()]
                return decoded_response(request, response.status_code, response_headers, bytes(body))

    def close(self):
        """Discard the handoff and its session values."""
        self._headers = None
        self._body = None


class FreshBrowserReadTransport(httpx.BaseTransport):
    """Capture a fresh sign-in in owned Chrome and return one direct HTTPS read."""

    def __init__(self, login_url, pages, browser, browser_path):
        """Validate fixed application URLs before opening the login window."""
        self.login_origin = origin(login_url)
        if not isinstance(pages, list) or len(pages) not in {2, 3}:
            raise BrowserError("Browser login requires a recorded landing page and read page.")
        fixed_pages = tuple(application_page_url(url) for url in pages)
        if any(url is None or origin(url) != self.login_origin for url in fixed_pages):
            raise BrowserError("Browser login requires the recorded sign-in website. Check --login-url.")
        self.landing, self.view, *self.redirect_documents = fixed_pages
        self.require_sign_in_transition = application_page_url(login_url) == self.landing
        self.session = BrowserSession(login_url, browser, browser_path, block_service_workers=True)
        self.used = False

    def handle_request(self, request):
        """Wait for sign-in, capture one application request, then close Chrome before the direct read."""
        if self.used or request.extensions.get("website_client_operation_kind") != "query":
            raise BrowserError("Browser login permits only one generated read.")
        if request.method != "POST" or not 0 < len(request.content) <= MAX_BODY_BYTES:
            raise BrowserError("Browser login requires a bounded GraphQL POST query.")
        origin(str(request.url))
        self.used = True
        with self.session as session:
            session.wait_for_landing(self.landing, require_sign_in_transition=self.require_sign_in_transition)
            self._limit_view_context(session)
            guard = FreshViewRequests(self.view, request, self.redirect_documents)
            session._connection.call("Network.enable", {"maxPostDataSize": MAX_BODY_BYTES})
            headers = _capture_headers(session, request, self.login_origin, self.view, guard)
        with BrowserSessionHandoff(request.url, request.content, headers) as handoff:
            return handoff.handle_request(request)

    def _limit_view_context(self, session):
        """Keep the page's network policy from being bypassed by workers or other frames."""

        def route_view_request(route):
            """Let CDP inspect the selected main frame and block other requests."""
            try:
                in_main_frame = route.request.frame == session._page.main_frame
            except Exception:
                in_main_frame = False
            if in_main_frame:
                route.continue_()
            else:
                route.abort("blockedbyclient")

        def block_socket(_socket):
            """Leave new sockets disconnected while the CLI owns the view navigation."""

        session._context.route("**/*", route_view_request)
        session._context.route_web_socket("**/*", block_socket)

    def close(self):
        """Disable the one-use transport after its owning HTTP client closes."""
        self.used = True


class FreshViewRequests:
    """Permit one exact native query and keep redirects inside the request boundary."""

    def __init__(self, view_url, query, redirect_documents):
        """Store the allowed documents and the installed client's serialized query."""
        self.view_url = view_url
        self.redirect_documents = frozenset(redirect_documents)
        self.query = query
        self.operation_name = json.loads(query.content)["operationName"]
        self.query_endpoint = urlsplit(str(query.url))._replace(query="")
        self.sent_query = False
        self.supporting_reads = 0
        self.view_redirected = False
        self.sent_posts = set()

    def paused(self, connection, event):
        """Continue or reject each Chrome request before it reaches the network."""
        if self._allows(event):
            if event["request"]["method"] == "POST":
                self.sent_posts.add(event["requestId"])
            connection.call("Fetch.continueRequest", {"requestId": event["requestId"]})
            return
        connection.call("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "BlockedByClient"})

    def document_allowed(self, value):
        """Recognize the selected address or its explicitly known application document."""
        address = urlunsplit(urlsplit(value)._replace(fragment=""))
        return address == self.view_url or address in self.redirect_documents

    def _allows(self, event):
        """Allow one native target query plus bounded supporting GraphQL reads on the same endpoint."""
        native = event["request"]
        if event.get("resourceType") == "Document":
            return self._allows_document(native, event.get("redirectedRequestId"))
        redirect_id = event.get("redirectedRequestId")
        if redirect_id in self.sent_posts:
            return False
        if native["method"] in {"GET", "HEAD", "OPTIONS"}:
            return True
        if redirect_id or native["method"] != self.query.method:
            return False
        if urlsplit(native["url"])._replace(query="") != self.query_endpoint:
            return False
        body = native.get("postData", "").encode()
        if native["url"] == str(self.query.url) and body == self.query.content:
            if self.sent_query:
                return False
            self.sent_query = True
            return True
        return self._allows_supporting_query(body)

    def _allows_document(self, native, redirect_id):
        """Allow the recorded GET and at most one redirect to a known same-site document."""
        if native["method"] != "GET":
            return False
        if not redirect_id:
            return native["url"] == self.view_url
        if self.view_redirected or native["url"] not in self.redirect_documents:
            return False
        self.view_redirected = True
        return True

    def _allows_supporting_query(self, body):
        """Let application shell queries complete while rejecting writes and duplicate target reads."""
        if self.supporting_reads >= MAX_VIEW_QUERIES or len(body) > MAX_VIEW_QUERY_BYTES:
            return False
        try:
            payload = json.loads(body)
            document = parse(payload["query"], max_tokens=20_000)
            selected = get_operation_ast(document, payload.get("operationName"))
            if selected is None or selected.operation.value != "query" or selected.name is None or selected.name.value == self.operation_name:
                return False
        except (GraphQLError, KeyError, TypeError, AttributeError, ValueError):
            return False
        self.supporting_reads += 1
        return True


def _capture_headers(session, request, login_origin, document_url=None, view_guard=None):
    """Read headers from the website request only after the scoped read succeeds."""
    page = session._page
    observer = NativePageRead(session, request, request.content, login_origin, TIMEOUT_SECONDS, MAX_BODY_BYTES)
    matching_request = None
    ambiguous = False

    def observe(candidate):
        """Keep only the matching main-frame request and detect duplicates."""
        nonlocal matching_request, ambiguous
        if candidate.method != "POST" or candidate.url != str(request.url):
            return
        if candidate.post_data_buffer != request.content or candidate.frame != page.main_frame:
            return
        ambiguous = matching_request is not None
        matching_request = candidate

    page.on("request", observe)
    try:
        sample = observer.read(document_url, view_guard)
        if view_guard is not None:
            try:
                data = sample.json()
                if not isinstance(data.get("data"), dict) or data.get("errors"):
                    raise ValueError()
            except (AttributeError, ValueError):
                raise BrowserError("The application query did not return signed-in GraphQL data. No direct read was sent.") from None
        if matching_request is None or ambiguous:
            raise BrowserError("Chrome did not provide exactly one matching request for the session handoff.")
        captured = matching_request.all_headers()
    finally:
        page.remove_listener("request", observe)
    return _application_headers(captured)


def _application_headers(captured):
    """Keep bounded end-to-end application headers and let HTTPX manage its connection."""
    excluded = HTTP_MANAGED_HEADERS | {name.strip().lower() for name in captured.get("connection", "").split(",")}
    headers = {name: value for name, value in captured.items() if name not in excluded and not name.startswith((":", "sec-", "proxy-"))}
    size = sum(len(name.encode()) + len(value.encode()) for name, value in headers.items())
    if size > MAX_HEADER_BYTES:
        raise BrowserError("Chrome's request headers exceed the handoff limit.")
    return headers
