"""Hand one authenticated GraphQL read from an open Chrome tab to Python HTTP."""

import ssl

import httpx

from .browser import AttachedBrowserSession, BrowserControlError, BrowserError, origin
from .http_response import decoded_response
from .native_page_read import NativePageRead

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
TIMEOUT_SECONDS = 30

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
        try:
            with AttachedBrowserSession(login_url, profile_directory, None) as session:
                headers = _capture_headers(session, request, origin(login_url))
        except BrowserControlError as error:
            raise BrowserError(f"Chrome handoff failed ({error.method}). {error.reason}. Python sent no API request.") from None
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


def _capture_headers(session, request, login_origin):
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
        observer.read()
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
