"""Hand one authenticated GraphQL read from an open Chrome tab to Python HTTP."""

import ssl
from collections.abc import Collection, Mapping
from os import PathLike
from typing import Self

import httpx
from playwright.sync_api import Request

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
    def capture(cls, *, endpoint: str, login_url: str, profile_directory: str | PathLike[str], body: bytes, max_body_bytes: int = MAX_BODY_BYTES) -> Self:
        """Observe the matching signed-in request and detach before returning.

        Args:
            endpoint: Exact HTTPS GraphQL API address.
            login_url: HTTPS website whose origin matches the existing Chrome tab.
            profile_directory: Absolute Chrome user-data directory containing DevToolsActivePort.
            body: Exact JSON request bytes for the generated GraphQL query.
            max_body_bytes: Maximum permitted body size in bytes.
        """
        origin(endpoint)
        if not isinstance(body, bytes) or not 0 < len(body) <= max_body_bytes:
            raise BrowserError("Supply the bounded JSON body of the generated GraphQL query.")
        request = httpx.Request("POST", endpoint, content=body)
        try:
            with AttachedBrowserSession(login_url, profile_directory, None) as session:
                headers = _capture_headers(session, request, origin(login_url))
        except BrowserControlError as error:
            raise BrowserError(f"Chrome handoff failed ({error.method}). {error.reason}. Python sent no API request.") from None
        return cls(request.url, body, headers)

    def __init__(self, endpoint: httpx.URL, body: bytes, headers: Mapping[str, str]) -> None:
        """Hold one approved request and the transient headers it needs.

        Args:
            endpoint: Exact canonical API URL from the captured HTTPX request.
            body: Captured query body used to check the outgoing HTTPX request.
            headers: Transient application headers from the matching browser request.
        """
        self._endpoint = endpoint
        self._body = body
        self._headers = headers

    def handle_request(self, request: httpx.Request, *, max_body_bytes: int = MAX_BODY_BYTES, timeout_seconds: float = TIMEOUT_SECONDS) -> httpx.Response:
        """Consume the matching request and send it with verified TLS and no redirects.

        Args:
            request: HTTPX request that must match the captured method, URL and body.
            max_body_bytes: Maximum permitted body size in bytes.
            timeout_seconds: Timeout in seconds for the handoff request or observation.
        """
        if self._headers is None:
            raise BrowserError("Capture a new session handoff before sending another request.")
        if request.method != "POST" or request.url != self._endpoint or request.content != self._body:
            raise BrowserError("The request does not match the captured GraphQL query.")
        headers = self._headers
        self.close()

        with httpx.Client(verify=ssl.create_default_context(), trust_env=False, timeout=timeout_seconds) as client:
            with client.stream("POST", self._endpoint, headers=headers, content=request.content, follow_redirects=False) as response:
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(body) + len(chunk) > max_body_bytes:
                        raise BrowserError("HTTP response exceeds the 8 MiB limit.")
                    body.extend(chunk)
                response_headers = [{"name": name, "value": value} for name, value in response.headers.multi_items()]
                return decoded_response(request, response.status_code, response_headers, bytes(body))

    def close(self) -> None:
        """Discard the handoff and its session values."""
        self._headers = None
        self._body = None


def _capture_headers(
    session: AttachedBrowserSession,
    request: httpx.Request,
    login_origin: tuple[str, int],
    *,
    max_body_bytes: int = MAX_BODY_BYTES,
    timeout_seconds: float = TIMEOUT_SECONDS,
) -> dict[str, str]:
    """Read headers from the website request only after the scoped read succeeds.

    Args:
        session: Attached Chrome session containing the selected application document.
        request: Generated HTTPX request to match against the browser's request.
        login_origin: Lowercase HTTPS hostname and effective port of the selected application.
        max_body_bytes: Maximum permitted body size in bytes.
        timeout_seconds: Timeout in seconds for the handoff request or observation.
    """
    page = session._page
    observer = NativePageRead(session, request, request.content, login_origin, timeout_seconds, max_body_bytes)
    matching_request = None
    ambiguous = False

    def observe(candidate: Request) -> None:
        """Keep only the matching main-frame request and detect duplicates.

        Args:
            candidate: Playwright request to check against the exact endpoint, body and main frame.
        """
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


def _application_headers(
    captured: Mapping[str, str], *, http_managed_headers: Collection[str] = HTTP_MANAGED_HEADERS, max_header_bytes: int = MAX_HEADER_BYTES
) -> dict[str, str]:
    """Keep bounded end-to-end application headers and let HTTPX manage its connection.

    Args:
        captured: Headers from the matching Playwright request, keyed by lowercase name.
        http_managed_headers: Lowercase header names managed by the HTTP client.
        max_header_bytes: Maximum combined header size in bytes.
    """
    excluded = http_managed_headers | {name.strip().lower() for name in captured.get("connection", "").split(",")}
    headers = {name: value for name, value in captured.items() if name not in excluded and not name.startswith((":", "sec-", "proxy-"))}
    size = sum(len(name.encode()) + len(value.encode()) for name, value in headers.items())
    if size > max_header_bytes:
        raise BrowserError("Chrome's request headers exceed the handoff limit.")
    return headers
