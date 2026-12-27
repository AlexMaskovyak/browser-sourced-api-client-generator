"""Browser events retain paired, bounded observations without private values."""

import json
from collections.abc import Callable
from functools import partial
from http import HTTPStatus
from typing import Never, TextIO
from unittest.mock import Mock, call

import pytest

from website_client.browser import BrowserSession
from website_client.capture import MAX_CAPTURE_BODY_BYTES, MAX_NETWORK_BUFFER_BYTES, NetworkCapture


def test_controlled_exploration_defers_body_reads_until_queue_is_drained() -> None:
    """A completed response waits for drain when exploration defers body reads."""
    capture, connection = _network_capture(defer_bodies=True)
    _send_request(capture)
    _send_response(capture)

    capture.event("Network.loadingFinished", {"requestId": "one"})

    connection.call.assert_not_called()

    capture.drain()

    connection.call.assert_called_once_with("Network.getResponseBody", {"requestId": "one"})


def test_immediate_capture_reads_body_before_navigation_can_evict_it() -> None:
    """Immediate capture reads on completion and drain does not retry after navigation."""
    capture, connection = _network_capture()
    _send_request(capture)
    _send_response(capture)

    capture.event("Network.loadingFinished", {"requestId": "one"})

    connection.call.assert_called_once_with("Network.getResponseBody", {"requestId": "one"})

    # Navigation can evict browser response data before the next terminal poll.
    connection.call.side_effect = RuntimeError("response evicted by navigation")
    capture.drain()

    observed_entries = capture.discovery.entries
    assert len(observed_entries) == 1
    assert not capture.pending
    assert connection.call.call_count == 1


def test_capture_discards_request_headers_and_sanitizes_response_values() -> None:
    """A page's cross-origin API request retains structure without header or body secrets."""
    capture, connection = _network_capture()
    connection.call.return_value = {
        "body": '{"id":"private-response"}',
        "base64Encoded": False,
    }

    _send_request(
        capture,
        url="https://api.example.test/items",
        headers={"Authorization": "private-token"},
    )

    pending_request = capture.pending["one"]["request"]
    assert "headers" not in pending_request, "Pending requests should omit browser headers."
    assert "private-token" not in json.dumps(capture.pending), "The pending request must omit the original header value."

    _send_response(capture)
    capture.event("Network.loadingFinished", {"requestId": "one"})

    exported_files = capture.discovery.files("browser")
    exported_entries = json.loads(exported_files["capture.har"])["log"]["entries"]
    assert len(exported_entries) == 1, "Capture must export one entry for the observed request."
    [exported_entry] = exported_entries
    observed_body = json.loads(exported_entry["response"]["content"]["text"])
    assert observed_body == {"id": "[REDACTED]"}, "The saved response must keep the id field with a redacted value."
    assert exported_entry["request"]["headers"] == [], "The saved HAR entry must omit request headers."
    files_with_private_values = [name for name, content in exported_files.items() if "private-token" in content or "private-response" in content]
    assert files_with_private_values == [], "No capture file may include the fixture header or body value."


def test_same_origin_redirect_records_both_har_entries_and_releases_prior_body_bytes() -> None:
    """A reused request ID records the redirect before the final response under that ID."""
    capture, connection = _network_capture()
    original_body = '{"count":1}'
    _send_request(capture, url="https://example.test/start", method="POST", post_data=original_body)
    assert capture.pending_bytes == len(original_body.encode()), "The original request body must occupy the queue."
    redirect_event = {
        "requestId": "one",
        "documentURL": "https://example.test/app",
        "type": "Fetch",
        "request": {"url": "https://example.test/items", "method": "GET"},
        "redirectResponse": {"status": 303, "mimeType": "text/plain"},
    }

    capture.event("Network.requestWillBeSent", redirect_event)

    assert capture.pending_bytes == 0, "The redirect must release the preceding POST body bytes."
    connection.call.assert_not_called()

    _send_response(capture)
    capture.event("Network.loadingFinished", {"requestId": "one"})

    observed_entries = [(entry["request"]["url"], entry["response"]["status"]) for entry in capture.discovery.entries]
    assert observed_entries == [
        ("https://example.test/start", 303),
        ("https://example.test/items", 200),
    ], "The redirect entry must retain HTTP 303 and precede the final HTTP 200 entry."
    connection.call.assert_called_once_with("Network.getResponseBody", {"requestId": "one"})


def test_foreign_document_events_are_ignored() -> None:
    """A foreign document cannot contribute pending requests or trigger body retrieval."""
    capture, connection = _network_capture()

    _send_request(capture, document_url="https://sso.test/login")
    assert capture.pending == {}, "A request from a foreign-origin document must be omitted before it enters the queue."

    _send_response(capture)
    capture.event("Network.loadingFinished", {"requestId": "one"})

    assert not capture.pending
    assert capture.discovery.entries == []
    connection.call.assert_not_called()


@pytest.mark.parametrize("defer_bodies", [False, True], ids=["immediate", "deferred"])
def test_reversed_completions_pair_each_body_with_its_request(defer_bodies: bool) -> None:
    """Two overlapping requests keep their own statuses and bodies in either read mode.

    Args:
        defer_bodies: Exercise reading at drain time instead of on completion.
    """
    capture, connection = _network_capture(defer_bodies=defer_bodies)
    connection.call.side_effect = [
        {"body": '{"second_field": 2}'},
        {"body": '{"first_field": 1}'},
    ]
    _send_request(capture, identifier="first", url="https://example.test/first")
    _send_request(capture, identifier="second", url="https://example.test/second")

    expected_entries = [
        ("https://example.test/second", 201, {"second_field"}),
        ("https://example.test/first", 200, {"first_field"}),
    ]
    expected_body_calls = [
        call("Network.getResponseBody", {"requestId": "second"}),
        call("Network.getResponseBody", {"requestId": "first"}),
    ]

    _send_response(capture, identifier="second", status=201)
    _send_response(capture, identifier="first", status=200)
    capture.event("Network.loadingFinished", {"requestId": "second"})
    capture.event("Network.loadingFinished", {"requestId": "first"})
    capture.drain()

    observed_entries = [
        (
            entry["request"]["url"],
            entry["response"]["status"],
            set(json.loads(entry["response"]["content"]["text"])),
        )
        for entry in capture.discovery.entries
    ]
    assert observed_entries == expected_entries, "Each response must stay with its request in completion order."
    assert connection.call.call_args_list == expected_body_calls, "Capture must read each response body once in completion order."
    assert not capture.pending, "Completed requests must leave the pending queue."


@pytest.mark.parametrize(
    "request_limit, body_limit_bytes, pending_limit_bytes, request_bodies, expected_pending_bytes",
    [
        (1, 10, 20, ["", ""], 0),
        (2, 2, 20, ["é", "éé"], 2),
        (3, 2, 3, ["é", "é"], 2),
    ],
    ids=["pending-request-count", "single-body-utf8-bytes", "total-pending-bytes"],
)
def test_pending_limits_reject_overflow_without_retaining_its_bytes(
    monkeypatch: pytest.MonkeyPatch,
    request_limit: int,
    body_limit_bytes: int,
    pending_limit_bytes: int,
    request_bodies: list[str],
    expected_pending_bytes: int,
) -> None:
    """A request over a count or UTF-8 byte limit adds no pending content.

    Args:
        monkeypatch: Sets smaller recorder limits for the two synthetic requests.
        request_limit: Maximum number of pending requests.
        body_limit_bytes: Maximum bytes in a single body.
        pending_limit_bytes: Maximum bytes across pending bodies.
        request_bodies: Text of the synthetic requests, in arrival order.
        expected_pending_bytes: Bytes from the accepted request's body.
    """
    capture, connection = _network_capture()
    record_request = partial(
        capture._record_request,
        pending_request_limit=request_limit,
        body_limit_bytes=body_limit_bytes,
        pending_body_limit_bytes=pending_limit_bytes,
    )
    monkeypatch.setattr(capture, "_record_request", record_request)

    for index, body in enumerate(request_bodies):
        _send_request(capture, identifier=str(index), method="POST", post_data=body)

    assert set(capture.pending) == {"0"}
    assert capture.pending_bytes == expected_pending_bytes
    assert capture.discovery.omitted == 1
    connection.call.assert_not_called()


@pytest.mark.parametrize("read_fails", [True, False], ids=["read-error", "oversized-body"])
def test_response_body_failure_preserves_endpoint_metadata_and_reports_gap(monkeypatch: pytest.MonkeyPatch, read_fails: bool) -> None:
    """A response retrieval failure or oversized body preserves the endpoint and counts the gap.

    Args:
        monkeypatch: Sets a recorder body limit small enough to exercise the overflow case.
        read_fails: Raise an error while retrieving the body instead of returning
            JSON larger than the recorder allows.
    """
    capture, connection = _network_capture()
    monkeypatch.setattr(capture, "_read_body", partial(capture._read_body, body_limit_bytes=8))
    if read_fails:
        connection.call.side_effect = RuntimeError("private-token")
    else:
        connection.call.return_value = {"body": '{"private":123}'}
    _send_request(capture)
    _send_response(capture)

    capture.event("Network.loadingFinished", {"requestId": "one"})
    capture.drain()

    assert capture.body_failures == 1, "Capture must count the unreadable response body."
    retained_entries = capture.discovery.entries
    assert len(retained_entries) == 1, "Capture must keep one HAR entry even when its response body is unavailable."
    [entry] = retained_entries
    assert entry["request"]["url"] == "https://example.test/items", "The HAR entry must retain the original request URL."
    assert entry["response"]["status"] == HTTPStatus.OK, "The missing body must leave the HTTP status intact."
    assert "text" not in entry["response"]["content"], "The entry must omit text when the browser cannot supply the body."
    assert len(capture.discovery.endpoints) == 1, "The request and response metadata must still identify one endpoint."


def test_manual_capture_applies_browser_buffer_and_cleans_up_when_cancelled(
    *, network_buffer_bytes: int = MAX_NETWORK_BUFFER_BYTES, body_limit_bytes: int = MAX_CAPTURE_BODY_BYTES
) -> None:
    """Cancelling capture detaches the listener and discards its queued work.

    Args:
        network_buffer_bytes: Expected total buffer bytes passed to Chrome.
        body_limit_bytes: Expected per-resource and request body bytes passed to Chrome.
    """
    capture, connection = _network_capture(defer_bodies=True)
    connection.on_event = None
    _send_request(capture)

    def cancel_after_completion(prompt: str, input_stream: TextIO | None, output_stream: TextIO | None, poll: Callable[[], None]) -> Never:
        """Deliver a browser completion while the prompt is open, then simulate cancellation.

        Args:
            prompt: Instructions displayed while the recorder waits for Enter.
            input_stream: Optional interactive input supplied to the recorder.
            output_stream: Optional destination for the prompt.
            poll: Callback the terminal normally runs while waiting for Enter.
        """
        connection.on_event("Network.loadingFinished", {"requestId": "one"})
        assert capture.finished, "The installed listener must queue the response before cancellation."
        raise KeyboardInterrupt

    capture.session.wait_for_enter.side_effect = cancel_after_completion
    expected_browser_calls = [
        call(
            "Network.enable",
            {
                "maxTotalBufferSize": network_buffer_bytes,
                "maxResourceBufferSize": body_limit_bytes,
                "maxPostDataSize": body_limit_bytes,
            },
        ),
        call("Network.disable"),
    ]

    with pytest.raises(KeyboardInterrupt):
        capture.run()

    assert connection.call.call_args_list == expected_browser_calls
    assert connection.on_event is None
    assert not capture.pending
    assert not capture.finished


def test_failed_load_releases_pending_body_without_fetching_response_body() -> None:
    """A failed load keeps its endpoint, counts a capture failure and releases request bytes."""
    capture, connection = _network_capture()
    _send_request(capture, method="POST", post_data="private-request")
    _send_response(capture)

    capture.event("Network.loadingFailed", {"requestId": "one"})

    assert capture.discovery.capture_failures == 1
    assert capture.body_failures == 0
    assert len(capture.discovery.endpoints) == 1
    assert not capture.pending
    assert capture.pending_bytes == 0
    connection.call.assert_not_called()


def _network_capture(*, defer_bodies: bool = False) -> tuple[NetworkCapture, Mock]:
    """Build a recorder for synthetic browser events at example.test.

    Args:
        defer_bodies: Read completed bodies during drain instead of on completion.

    Returns:
        The recorder and its mock connection for configuring responses and
        checking protocol calls. The default response body is an empty JSON object.
    """
    connection = Mock()
    connection.call.return_value = {"body": "{}"}
    session = Mock(spec=BrowserSession, _connection=connection, _origin=("example.test", 443))
    return NetworkCapture(session, defer_bodies=defer_bodies), connection


def _send_request(
    capture: NetworkCapture,
    *,
    identifier: str = "one",
    url: str = "https://example.test/items",
    method: str = "GET",
    document_url: str = "https://example.test/app",
    headers: dict[str, str] | None = None,
    post_data: str = "",
) -> None:
    """Deliver one synthetic Chrome event to start recording a fetch request.

    Args:
        capture: Recorder that receives the event.
        identifier: Request ID to reuse for response and completion events.
        url: Destination address of the synthetic request.
        method: HTTP method in the Chrome request event.
        document_url: Address of the page that sent it.
        headers: Synthetic request headers, or None to send an empty mapping.
        post_data: Text to include in the request body.
    """
    capture.event(
        "Network.requestWillBeSent",
        {
            "requestId": identifier,
            "documentURL": document_url,
            "type": "Fetch",
            "request": {
                "url": url,
                "method": method,
                "headers": headers or {},
                "postData": post_data,
            },
        },
    )


def _send_response(capture: NetworkCapture, *, identifier: str = "one", status: int = 200) -> None:
    """Deliver JSON response metadata for a pending request.

    Args:
        capture: Recorder receiving the response event.
        identifier: ID of the request that received the response.
        status: HTTP status to include in the synthetic response event.
    """
    capture.event(
        "Network.responseReceived",
        {
            "requestId": identifier,
            "response": {"status": status, "mimeType": "application/json"},
        },
    )
