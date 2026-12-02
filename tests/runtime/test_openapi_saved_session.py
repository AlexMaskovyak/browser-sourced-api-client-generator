"""Enforce the recorded REST API's scope before loading request cookies."""

import httpx
import pytest

from website_client.public_runtime import OpenAPIProfileTransport, OperationError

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
def test_saved_openapi_transport_rejects_requests_outside_its_api(method: str, url: str) -> None:
    """Reject foreign hosts, sibling paths, decoded traversal and writes before a request can start.

    Args:
        method: HTTP method to check against the read-only transport.
        url: Destination to check against the recorded API base URL.
    """
    no_fetch_context = object()
    transport = OpenAPIProfileTransport(no_fetch_context, API_BASE_URL)
    request = httpx.Request(method, url)

    with pytest.raises(OperationError, match="^request_outside_supported_scope$"):
        transport.handle_request(request)
