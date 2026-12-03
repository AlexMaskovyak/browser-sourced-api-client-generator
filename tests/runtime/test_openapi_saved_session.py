"""Enforce the recorded REST API's scope before loading request cookies."""

import gzip

import httpx
import pytest

from website_client.http_response import decoded_response
from website_client.public_runtime import OpenAPIProfileTransport, OperationError, SavedSessionCookies

API_BASE_URL = "https://api.example.test/v1"


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("GET", "https://other.example.test/v1/record"),
        ("GET", "https://api.example.test/v10/record"),
        ("GET", "https://api.example.test/v1/%2e%2e/record"),
        ("POST", "https://api.example.test/v1/record"),
    ],
)
def test_saved_openapi_transport_rejects_requests_outside_its_api(method: str, url: str, *, api_base_url: str = API_BASE_URL) -> None:
    """Reject foreign hosts, sibling paths, decoded traversal and writes before a request can start.

    Args:
        method: HTTP method to check against the read-only transport.
        url: Destination to check against the recorded API base URL.
        api_base_url: Base URL of the synthetic OpenAPI service.
    """
    cookies = SavedSessionCookies({"cookies": [], "origins": []}, api_base_url)
    request = httpx.Request(method, url)

    with OpenAPIProfileTransport(cookies, api_base_url) as transport:
        with pytest.raises(OperationError, match="^request_outside_supported_scope$"):
            transport.handle_request(request)


def test_profile_cookies_retain_host_path_secure_and_expiration_rules(*, api_base_url: str = API_BASE_URL) -> None:
    """Send only cookies whose domain, path, Secure flag and expiration permit the request.

    Args:
        api_base_url: Base URL of the synthetic OpenAPI service.
    """
    cookies = SavedSessionCookies(
        {
            "cookies": [
                {"name": "login_only", "value": "private", "domain": "example.test", "path": "/"},
                {"name": "parent", "value": "shared", "domain": ".example.test", "path": "/v1", "secure": True},
                {"name": "api_only", "value": "current", "domain": "api.example.test", "path": "/v1"},
                {"name": "expired", "value": "old", "domain": "api.example.test", "path": "/", "expires": 1},
            ],
            "origins": [],
        },
        api_base_url,
    )
    api_request = httpx.Request("GET", f"{api_base_url}/record")
    sibling_path = httpx.Request("GET", "https://api.example.test/v10/record")
    insecure_request = httpx.Request("GET", "http://api.example.test/v1/record")

    for request in (api_request, sibling_path, insecure_request):
        cookies.set_cookie_header(request)

    assert api_request.headers["cookie"] == "parent=shared; api_only=current"
    assert "cookie" not in sibling_path.headers
    assert insecure_request.headers["cookie"] == "api_only=current"


def test_profile_cookies_apply_removals_without_discarding_login_state(*, api_base_url: str = API_BASE_URL) -> None:
    """Carry response cookie removal across reads while leaving the login host and storage intact.

    Args:
        api_base_url: Base URL of the synthetic OpenAPI service.
    """
    login_cookie = {"name": "session", "value": "login", "domain": "example.test", "path": "/"}
    api_cookie = {"name": "session", "value": "old", "domain": "api.example.test", "path": "/"}
    origins = [{"origin": "https://example.test", "localStorage": [{"name": "fixture", "value": "saved"}]}]
    cookies = SavedSessionCookies({"cookies": [login_cookie, api_cookie], "origins": origins}, api_base_url)

    request = httpx.Request("GET", f"{api_base_url}/record")
    response = httpx.Response(
        200,
        request=request,
        headers=[
            ("Set-Cookie", "session=; Max-Age=0; Path=/"),
            ("Set-Cookie", "renewed=fresh; Secure; HTTPONLY; SAMESITE=none; Path=/"),
        ],
    )
    cookies.extract_cookies(response)
    refreshed_state = cookies.storage_state()
    reopened = SavedSessionCookies(refreshed_state, api_base_url)
    next_request = httpx.Request("GET", f"{api_base_url}/record")
    reopened.set_cookie_header(next_request)

    assert next_request.headers["cookie"] == "renewed=fresh"
    assert refreshed_state["cookies"][0] == login_cookie
    assert refreshed_state["cookies"][1]["domain"] == "api.example.test"
    assert refreshed_state["cookies"][1]["httpOnly"]
    assert refreshed_state["cookies"][1]["sameSite"] == "None"
    assert refreshed_state["origins"] == origins


def test_saved_request_derives_host_and_cookie_headers_from_the_recorded_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Send cookies only with the recorded API's Host header, including for internationalized names.

    Args:
        monkeypatch: Records the request HTTPX's network transport would send.
    """
    endpoint = "https://xn--bcher-kva.example:8443/v1"
    state = {"cookies": [{"name": "session", "value": "saved", "domain": "xn--bcher-kva.example", "path": "/v1"}]}
    cookies = SavedSessionCookies(state, endpoint)
    outgoing_requests: list[httpx.Request] = []

    def record_request(_transport: httpx.HTTPTransport, outgoing_request: httpx.Request) -> httpx.Response:
        """Save the final outgoing request and return a successful fixture response.

        Args:
            _transport: HTTPX network transport replaced by this recorder.
            outgoing_request: Request after applying the recorded destination and cookies.
        """
        outgoing_requests.append(outgoing_request)
        return httpx.Response(200, content=b"{}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", record_request)
    supplied_headers = {"Host": "other.example", "Cookie": "session=supplied"}
    request = httpx.Request("GET", f"{endpoint}/record", headers=supplied_headers)
    with OpenAPIProfileTransport(cookies, endpoint) as transport:
        transport.handle_request(request)

    assert len(outgoing_requests) == 1
    assert outgoing_requests[0].headers["host"] == "xn--bcher-kva.example:8443"
    assert outgoing_requests[0].headers["cookie"] == "session=saved"


@pytest.mark.parametrize("exceeds_limit", ["transfer", "decoded"])
def test_saved_request_checks_transfer_and_decompressed_sizes(exceeds_limit: str, monkeypatch: pytest.MonkeyPatch, *, api_base_url: str = API_BASE_URL) -> None:
    """Reject an oversized transfer and a small compressed transfer that expands beyond the limit.

    Args:
        exceeds_limit: Identifies whether the transfer or only its decoded body exceeds the limit.
        monkeypatch: Supplies the HTTPX transport's raw response without making a network request.
        api_base_url: Base URL of the synthetic OpenAPI service.
    """
    max_response_bytes = 64
    if exceeds_limit == "transfer":
        response_headers = {"Content-Length": str(max_response_bytes + 1)}
        response_stream = httpx.ByteStream(b"")
    else:
        encoded_body = gzip.compress(b"x" * (max_response_bytes + 1))
        response_headers = {"Content-Encoding": "gzip", "Content-Length": str(len(encoded_body))}
        response_stream = httpx.ByteStream(encoded_body)

    def respond(_transport: httpx.HTTPTransport, _request: httpx.Request) -> httpx.Response:
        """Return the raw response for the selected size case.

        Args:
            _transport: HTTPX network transport bypassed by the fixture.
            _request: HTTPS request to which the fixture responds.
        """
        return httpx.Response(200, headers=response_headers, stream=response_stream)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    cookies = SavedSessionCookies({"cookies": [], "origins": []}, api_base_url)
    request = httpx.Request("GET", f"{api_base_url}/message")

    with OpenAPIProfileTransport(cookies, api_base_url, max_response_bytes=max_response_bytes) as transport:
        with pytest.raises(OperationError, match="^response_too_large$"):
            transport.handle_request(request)


def test_decoded_response_uses_the_supplied_wire_header_policy(*, api_base_url: str = API_BASE_URL) -> None:
    """A caller-supplied header policy drops the selected field and keeps repeated cookies.

    Args:
        api_base_url: Base URL of the synthetic OpenAPI service.
    """
    request = httpx.Request("GET", f"{api_base_url}/message")
    response_headers = [
        {"name": "X-Encoded-Fixture", "value": "remove"},
        {"name": "Set-Cookie", "value": "first=1"},
        {"name": "Set-Cookie", "value": "second=2"},
    ]

    response = decoded_response(request, 200, response_headers, b"ok", wire_body_headers={"x-encoded-fixture"})

    assert "x-encoded-fixture" not in response.headers, "The supplied transfer field must be removed from the decoded response."
    assert response.headers.get_list("set-cookie") == ["first=1", "second=2"], "Both server cookie updates must remain available."
