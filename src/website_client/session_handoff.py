"""Use exact authenticated reads observed in Chrome over direct Python HTTPS."""

import json
import ssl
from urllib.parse import urlsplit, urlunsplit

import httpx
from graphql import GraphQLError, get_operation_ast, parse
from graphql.language.ast import OperationDefinitionNode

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
        return _send_https(request, headers)

    def close(self):
        """Discard the handoff and its session values."""
        self._headers = None
        self._body = None


class FreshBrowserReadTransport(httpx.BaseTransport):
    """Capture a fresh sign-in in owned Chrome and return one direct HTTPS read."""

    def __init__(self, login_url, pages, browser, browser_path):
        """Validate fixed application URLs before opening the login window."""
        self.sign_in = FreshReadSignIn(login_url, [(None, pages)], browser, browser_path)
        self.used = False

    def handle_request(self, request):
        """Wait for sign-in, capture one application request, then close Chrome before the direct read."""
        if self.used or request.extensions.get("website_client_operation_kind") != "query":
            raise BrowserError("Browser login permits only one generated read.")
        self.used = True
        headers = self.sign_in.capture({None: request})[_request_key(request)]
        with BrowserSessionHandoff(request.url, request.content, headers) as handoff:
            return handoff.handle_request(request)

    def close(self):
        """Disable the one-use transport after its owning HTTP client closes."""
        self.used = True


class SignedInReads(httpx.BaseTransport):
    """Send only exact requests whose session headers were observed before Chrome closed."""

    def __init__(self, captured_headers):
        """Take ownership of the in-memory header map for this shell session."""
        self._captured_headers = captured_headers

    def set_captured_headers(self, captured_headers):
        """Activate the captured reads after Chrome has closed."""
        self._captured_headers = captured_headers

    def handle_request(self, request):
        """Send one selected read and discard all session data on authorization failure."""
        headers = self._captured_headers.get(_request_key(request))
        if headers is None or request.extensions.get("website_client_operation_kind") != "query":
            raise BrowserError("The request does not match a read captured for this shell.")
        response = _send_https(request, headers, read_success_body_only=True)
        if response.status_code in {401, 403}:
            self.close()
        response.headers.pop("set-cookie", None)
        return response

    def close(self):
        """Discard the session values for every captured operation."""
        self._captured_headers.clear()


class FreshReadSignIn:
    """Observe approved reads in one temporary browser and return their in-memory headers."""

    def __init__(self, login_url, operation_pages, browser="chrome", browser_path=None):
        """Validate every recorded page and group queries by navigation before opening Chrome."""
        self.login_origin = origin(login_url)
        groups = {}
        landings = set()
        for name, pages in operation_pages:
            if not isinstance(pages, list) or len(pages) not in {2, 3}:
                raise BrowserError("Browser login requires a recorded landing page and read page.")
            fixed_pages = tuple(application_page_url(url) for url in pages)
            if any(url is None or origin(url) != self.login_origin for url in fixed_pages):
                raise BrowserError("Browser login requires the recorded sign-in website. Check --login-url.")
            landing, *view = fixed_pages
            landings.add(landing)
            groups.setdefault(tuple(view), []).append(name)
        if len(landings) != 1:
            raise BrowserError("Browser login requires one recorded page that confirms sign-in.")
        self.landing = landings.pop()
        self.groups = groups
        self.require_sign_in_transition = application_page_url(login_url) == self.landing
        self.session = BrowserSession(login_url, browser, browser_path, block_service_workers=True)

    def capture(self, requests, *, prompt=None):
        """Wait for sign-in, observe each read on its own page, and close Chrome before returning."""
        for request in requests.values():
            if request.method != "POST" or not 0 < len(request.content) <= MAX_BODY_BYTES:
                raise BrowserError("Browser login requires a bounded GraphQL POST query.")
            origin(str(request.url))
        with self.session as session:
            session.wait_for_landing(self.landing, require_sign_in_transition=self.require_sign_in_transition, prompt=prompt)
            self._limit_view_context(session)
            session._connection.on_event = self._reject_paused_request
            session._connection.call("Network.enable", {"maxPostDataSize": MAX_BODY_BYTES})
            session._connection.call("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
            headers = {}
            for (view, *redirect_documents), names in self.groups.items():
                selected = tuple(requests[name] for name in names)
                headers.update(self._capture_view(session, selected, view, redirect_documents, requests.keys()))
        return headers

    def _capture_view(self, session, requests, view, redirect_documents, operation_names):
        """Capture all selected queries from one visit to the recorded view."""
        reads = _native_page_reads(session, requests, self.login_origin)
        guard = FreshViewRequests(view, requests, redirect_documents, operation_names=operation_names)
        return _observed_headers(session, reads, view, guard)

    def _reject_paused_request(self, method, event):
        """Keep Fetch interception closed to requests between view navigations."""
        if method == "Fetch.requestPaused":
            self.session._connection.call("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "BlockedByClient"})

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


class FreshViewRequests:
    """Permit each exact native query once and keep redirects inside the request boundary."""

    def __init__(self, view_url, queries, redirect_documents, *, operation_names=()):
        """Store the allowed documents and exact queries serialized by the installed client."""
        if isinstance(queries, httpx.Request):
            queries = (queries,)
        self.view_url = view_url
        self.redirect_documents = frozenset(redirect_documents)
        self.query_endpoints = {urlsplit(str(query.url))._replace(query="") for query in queries}
        self.pending_queries = {_request_key(query) for query in queries}
        self.selected_query_names = {_query_name(query) for query in queries} | set(operation_names)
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
        if redirect_id or native["method"] != "POST":
            return False
        if urlsplit(native["url"])._replace(query="") not in self.query_endpoints:
            return False
        body = native.get("postData", "").encode()
        key = (native["method"], native["url"], body)
        if key in self.pending_queries:
            self.pending_queries.remove(key)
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
            operations = (item for item in document.definitions if isinstance(item, OperationDefinitionNode))
            if any(item.operation.value != "query" or (item.name and item.name.value in self.selected_query_names) for item in operations):
                return False
            selected = get_operation_ast(document, payload.get("operationName"))
            if selected is None or selected.operation.value != "query" or selected.name is None or selected.name.value in self.selected_query_names:
                return False
        except (GraphQLError, KeyError, TypeError, AttributeError, ValueError):
            return False
        self.supporting_reads += 1
        return True


def _capture_headers(session, request, login_origin):
    """Read headers from the website request only after the scoped read succeeds."""
    reads = _native_page_reads(session, (request,), login_origin)
    return _observed_headers(session, reads, None, None)[_request_key(request)]


def _native_page_reads(session, requests, login_origin):
    """Create a bounded observer for each exact generated request."""
    return tuple(NativePageRead(session, request, request.content, login_origin, TIMEOUT_SECONDS, MAX_BODY_BYTES) for request in requests)


def _observed_headers(session, reads, document_url, view_guard):
    """Collect the headers of each matching main-frame request with a successful response."""
    page = session._page
    expected = {_request_key(read.request) for read in reads}
    urls = {url for _, url, _ in expected}
    matches = {}
    ambiguous = set()

    def observe(candidate):
        """Keep only the matching main-frame request and detect duplicates."""
        if candidate.method != "POST" or candidate.url not in urls or candidate.frame != page.main_frame:
            return
        key = (candidate.method, candidate.url, candidate.post_data_buffer)
        if key not in expected:
            return
        if key in matches:
            ambiguous.add(key)
        matches[key] = candidate

    page.on("request", observe)
    try:
        samples = reads[0].read_page(reads, document_url, view_guard)
        if view_guard is not None:
            for sample in samples:
                _validate_sample(sample)
        if matches.keys() != expected or ambiguous:
            raise BrowserError("Chrome did not provide exactly one matching request for the session handoff.")
        return {key: _application_headers(candidate.all_headers()) for key, candidate in matches.items()}
    finally:
        page.remove_listener("request", observe)


def _validate_sample(sample):
    """Reject an unsuccessful GraphQL result before retaining its request headers."""
    try:
        data = sample.json()
        if not isinstance(data.get("data"), dict) or data.get("errors"):
            raise ValueError()
    except (AttributeError, ValueError):
        raise BrowserError("The application query did not return signed-in GraphQL data. No direct read was sent.") from None


def _request_key(request):
    """Identify the request by its exact method, endpoint and serialized body."""
    return request.method, str(request.url), request.content


def _query_name(request):
    """Read the selected GraphQL name even when the browser omits operationName."""
    payload = json.loads(request.content)
    selected = get_operation_ast(parse(payload["query"], max_tokens=20_000), payload.get("operationName"))
    return selected.name.value if selected is not None and selected.name is not None else None


def _send_https(request, headers, *, read_success_body_only=False):
    """Send one request over verified TLS with bounded decoded bytes and no redirect or retry."""
    with httpx.Client(verify=ssl.create_default_context(), trust_env=False, timeout=TIMEOUT_SECONDS) as client:
        with client.stream(request.method, request.url, headers=headers, content=request.content, follow_redirects=False) as response:
            if read_success_body_only and not response.is_success:
                return httpx.Response(response.status_code, request=request)
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                if len(body) + len(chunk) > MAX_BODY_BYTES:
                    raise BrowserError("HTTP response exceeds the 8 MiB limit.")
                body.extend(chunk)
            response_headers = [{"name": name, "value": value} for name, value in response.headers.multi_items()]
            return decoded_response(request, response.status_code, response_headers, bytes(body))


def _application_headers(captured):
    """Keep bounded end-to-end application headers and let HTTPX manage its connection."""
    excluded = HTTP_MANAGED_HEADERS | {name.strip().lower() for name in captured.get("connection", "").split(",")}
    headers = {name: value for name, value in captured.items() if name not in excluded and not name.startswith((":", "sec-", "proxy-"))}
    size = sum(len(name.encode()) + len(value.encode()) for name, value in headers.items())
    if size > MAX_HEADER_BYTES:
        raise BrowserError("Chrome's request headers exceed the handoff limit.")
    return headers
