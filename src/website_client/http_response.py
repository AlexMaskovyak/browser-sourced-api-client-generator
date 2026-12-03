"""Read HTTP responses within the client limit and preserve their decoded metadata."""

from collections.abc import Collection, Iterable, Mapping

import httpx

# These describe the encoded transfer. HTTPX computes the length of the supplied body.
WIRE_BODY_HEADERS = frozenset({"content-encoding", "transfer-encoding", "content-length"})
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
AUTHENTICATION_REQUIRED = "authentication_required"
LOGIN_REQUIRED_MESSAGE = "Run the installed client's login command."


class ResponseTooLarge(RuntimeError):
    """The decoded response crossed the client's size limit."""


def read_decoded_response_body(response: httpx.Response, *, max_response_bytes: int = MAX_RESPONSE_BYTES) -> bytes:
    """Read chunks while enforcing the limit on decoded bytes.

    Args:
        response: Open HTTPX response whose stream the caller owns.
        max_response_bytes: Maximum decoded response size in bytes.
    """
    decoded_chunks = response.iter_bytes()
    response_body = bytearray()
    for chunk in decoded_chunks:
        if len(response_body) + len(chunk) > max_response_bytes:
            raise ResponseTooLarge(f"Endpoint response exceeds the {max_response_bytes:,}-byte limit.")
        response_body.extend(chunk)
    return bytes(response_body)


def decoded_response(
    request: httpx.Request,
    status_code: int,
    headers: Iterable[Mapping[str, str]],
    body: bytes,
    *,
    wire_body_headers: Collection[str] = WIRE_BODY_HEADERS,
) -> httpx.Response:
    """Preserve response metadata and repeated headers that still apply to the decoded bytes.

    Args:
        request: Original request for the returned HTTPX response.
        status_code: HTTP status returned by the server.
        headers: Response header records, including repeated field names.
        body: Response body after decoding any content encoding.
        wire_body_headers: Lowercase transfer header names to drop from the decoded response.
    """
    retained_headers = ((header["name"], header["value"]) for header in headers if header["name"].lower() not in wire_body_headers)
    decoded_headers = list(retained_headers)
    return httpx.Response(status_code, headers=decoded_headers, content=body, request=request)
