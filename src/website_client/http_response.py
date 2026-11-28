"""Build SDK responses from bytes already decoded by the browser or Playwright."""

import httpx


# These describe the encoded transfer. HTTPX computes the length of the supplied body.
WIRE_BODY_HEADERS = {"content-encoding", "transfer-encoding", "content-length"}


def decoded_response(request, status_code, headers, body):
    """Preserve response metadata and repeated headers that still apply to the decoded bytes."""
    decoded_headers = [
        (header["name"], header["value"])
        for header in headers
        if header["name"].lower() not in WIRE_BODY_HEADERS
    ]
    return httpx.Response(status_code, headers=decoded_headers, content=body, request=request)
