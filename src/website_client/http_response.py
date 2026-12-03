"""Read HTTP responses within the client limit and preserve their decoded metadata."""

from collections.abc import Iterable, Mapping

import httpx

# These describe the encoded transfer. HTTPX computes the length of the supplied body.
WIRE_BODY_HEADERS = {"content-encoding", "transfer-encoding", "content-length"}
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class ResponseTooLarge(RuntimeError):
    """The decoded response crossed the client's size limit."""


def read_decoded_response_body(response: httpx.Response) -> bytes:
    """Read chunks while enforcing the limit on decoded bytes.

    Args:
        response: Open HTTPX response whose stream the caller owns.
    """
    decoded_chunks = response.iter_bytes()
    response_body = bytearray()
    for chunk in decoded_chunks:
        if len(response_body) + len(chunk) > MAX_RESPONSE_BYTES:
            raise ResponseTooLarge("Endpoint response exceeds the 8 MiB limit.")
        response_body.extend(chunk)
    return bytes(response_body)


def decoded_response(request: httpx.Request, status_code: int, headers: Iterable[Mapping[str, str]], body: bytes) -> httpx.Response:
    """Preserve response metadata and repeated headers that still apply to the decoded bytes.

    Args:
        request: Original request for the returned HTTPX response.
        status_code: HTTP status returned by the server.
        headers: Response header records, including repeated field names.
        body: Response body after decoding any content encoding.
    """
    retained_headers = ((header["name"], header["value"]) for header in headers if header["name"].lower() not in WIRE_BODY_HEADERS)
    decoded_headers = list(retained_headers)
    return httpx.Response(status_code, headers=decoded_headers, content=body, request=request)
