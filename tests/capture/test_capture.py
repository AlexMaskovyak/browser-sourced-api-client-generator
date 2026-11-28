"""Browser events retain paired, bounded observations without private values."""

import json
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from website_client.capture import NetworkCapture


def test_controlled_exploration_defers_body_reads_until_queue_is_drained():
    """A completed response waits for drain when exploration defers body reads."""
    capture, connection = _network_capture(defer_bodies=True)
    _send_request(capture)
    _send_response(capture)

    capture.event("Network.loadingFinished", {"requestId": "one"})

    connection.call.assert_not_called()

    capture.drain()

    connection.call.assert_called_once_with("Network.getResponseBody", {"requestId": "one"})


def test_immediate_capture_reads_body_before_navigation_can_evict_it():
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


def test_capture_discards_request_headers_and_sanitizes_response_values():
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

    observed_pending = json.dumps(capture.pending)
    assert "private-token" not in observed_pending

    _send_response(capture)
    capture.event("Network.loadingFinished", {"requestId": "one"})

    observed_files = json.dumps(capture.discovery.files("browser"))
    assert "private-response" not in observed_files
    assert len(capture.discovery.entries) == 1


def test_foreign_document_events_are_ignored():
    """A foreign document cannot contribute pending requests or trigger body retrieval."""
    capture, connection = _network_capture()

    _send_request(capture, document_url="https://sso.test/login")
    _send_response(capture)
    capture.event("Network.loadingFinished", {"requestId": "one"})

    assert not capture.pending
    assert capture.discovery.entries == []
    connection.call.assert_not_called()


@pytest.mark.parametrize("defer_bodies", [False, True], ids=["immediate", "deferred"])
def test_reversed_completions_pair_each_body_with_its_request(defer_bodies):
    """Two overlapping requests keep their own statuses and bodies in either read mode."""
    capture, connection = _network_capture(defer_bodies=defer_bodies)
    connection.call.side_effect = [
        {"body": '{"second_field": 2}'},
        {"body": '{"first_field": 1}'},
    ]
    _send_request(capture, identifier="first", url="https://example.test/first")
    _send_request(capture, identifier="second", url="https://example.test/second")

    _send_response(capture, identifier="second", status=201)
    _send_response(capture, identifier="first", status=200)
    capture.event("Network.loadingFinished", {"requestId": "second"})
    capture.event("Network.loadingFinished", {"requestId": "first"})
    capture.drain()

    observed_exchanges = [
        (
            entry["request"]["url"],
            entry["response"]["status"],
            set(json.loads(entry["response"]["content"]["text"])),
        )
        for entry in capture.discovery.entries
    ]
    expected_exchanges = [
        ("https://example.test/second", 201, {"second_field"}),
        ("https://example.test/first", 200, {"first_field"}),
    ]
    expected_body_calls = [
        call("Network.getResponseBody", {"requestId": "second"}),
        call("Network.getResponseBody", {"requestId": "first"}),
    ]
    assert observed_exchanges == expected_exchanges
    assert connection.call.call_args_list == expected_body_calls
    assert not capture.pending


@pytest.mark.parametrize(
    "request_limit, body_limit_bytes, pending_limit_bytes, request_bodies, expected_ids",
    [
        (1, 10, 20, ["", ""], {"0"}),
        (2, 2, 20, ["é", "éé"], {"0"}),
        (3, 2, 3, ["é", "é"], {"0"}),
    ],
    ids=["pending-request-count", "single-body-utf8-bytes", "total-pending-bytes"],
)
def test_pending_limits_reject_overflow_without_retaining_its_bytes(
    monkeypatch,
    request_limit,
    body_limit_bytes,
    pending_limit_bytes,
    request_bodies,
    expected_ids,
):
    """Request count and UTF-8 body budgets admit the boundary and omit the overflow."""
    monkeypatch.setattr("website_client.capture.MAX_PENDING_REQUESTS", request_limit)
    monkeypatch.setattr("website_client.capture.MAX_CAPTURE_BODY_BYTES", body_limit_bytes)
    monkeypatch.setattr("website_client.capture.MAX_PENDING_BODY_BYTES", pending_limit_bytes)
    capture, connection = _network_capture()
    expected_pending_bytes = len(request_bodies[0].encode("utf-8"))

    for index, body in enumerate(request_bodies):
        _send_request(capture, identifier=str(index), post_data=body)

    assert set(capture.pending) == expected_ids
    assert capture.pending_bytes == expected_pending_bytes
    assert capture.discovery.omitted == 1
    connection.call.assert_not_called()


def test_response_body_failure_preserves_endpoint_metadata_and_reports_gap():
    """A body-read exception increments the failure count and preserves the endpoint."""
    capture, connection = _network_capture()
    connection.call.side_effect = RuntimeError("private-token")
    _send_request(capture)
    _send_response(capture)

    capture.event("Network.loadingFinished", {"requestId": "one"})
    capture.drain()

    assert capture.body_failures == 1
    assert len(capture.discovery.endpoints) == 1


def test_failed_load_releases_pending_body_without_fetching_response_body():
    """A failed load keeps its endpoint, counts a capture failure and releases request bytes."""
    capture, connection = _network_capture()
    _send_request(capture, post_data="private-request")
    _send_response(capture)

    capture.event("Network.loadingFailed", {"requestId": "one"})

    assert capture.discovery.capture_failures == 1
    assert capture.body_failures == 0
    assert len(capture.discovery.endpoints) == 1
    assert not capture.pending
    assert capture.pending_bytes == 0
    connection.call.assert_not_called()


def _network_capture(*, defer_bodies=False):
    """Return a recorder and browser connection whose response body defaults to empty JSON."""
    connection = Mock()
    connection.call.return_value = {"body": "{}"}
    session = SimpleNamespace(_connection=connection, _origin=("example.test", 443))
    return NetworkCapture(session, defer_bodies=defer_bodies), connection


def _send_request(
    capture,
    *,
    identifier="one",
    url="https://example.test/items",
    document_url="https://example.test/app",
    headers=None,
    post_data="",
):
    """Deliver one synthetic fetch request with an explicit browser request identifier."""
    capture.event(
        "Network.requestWillBeSent",
        {
            "requestId": identifier,
            "documentURL": document_url,
            "type": "Fetch",
            "request": {
                "url": url,
                "method": "GET",
                "headers": headers or {},
                "postData": post_data,
            },
        },
    )


def _send_response(capture, *, identifier="one", status=200):
    """Deliver JSON response metadata for the selected browser request identifier."""
    capture.event(
        "Network.responseReceived",
        {
            "requestId": identifier,
            "response": {"status": status, "mimeType": "application/json"},
        },
    )
