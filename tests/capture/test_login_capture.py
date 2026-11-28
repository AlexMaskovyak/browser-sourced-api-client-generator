"""The login listener must never pair a same-origin request with a redirected body."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from website_client.login_capture import LoginCapture


def test_redirect_cannot_attach_cross_origin_response_to_allowed_request():
    """A redirect to another origin discards the pending login read without fetching its body."""
    capture, connection = _login_listener()

    _send_request(capture, "https://example.test/records?record_id=private-id")
    _send_request(capture, "https://external.test/records")
    _complete_request(capture)

    assert capture.capture.discovery.entries == []
    connection.call.assert_not_called()
    assert capture.capture.pending_bytes == 0


def test_capture_retains_query_names_and_types_without_values():
    """Login capture retains query and response structure while replacing private values."""
    capture, _ = _login_listener()

    _send_request(capture, "https://example.test/records?record_id=private-id")
    _complete_request(capture)

    [entry] = capture.capture.discovery.entries
    expected_query_arguments = [{"name": "record_id", "value": "[REDACTED]"}]
    expected_response_body = {
        "id": "[REDACTED]",
        "subject": "[REDACTED]",
    }
    observed_query_arguments = entry["request"]["queryString"]
    observed_response_body = json.loads(entry["response"]["content"]["text"])
    assert "private-" not in json.dumps(entry)
    assert observed_query_arguments == expected_query_arguments
    assert observed_response_body == expected_response_body


@pytest.mark.parametrize(
    "url, method",
    [
        ("https://example.test/login", "POST"),
        ("https://external.test/records", "GET"),
    ],
    ids=["login-write", "external-read"],
)
def test_login_write_and_external_reads_are_never_retained(url, method):
    """Login writes and foreign reads produce no entries or response-body requests."""
    capture, connection = _login_listener()

    _send_request(capture, url, method)
    _complete_request(capture)

    assert capture.capture.discovery.entries == []
    connection.call.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "https://example.test/records/0123456789abcdef01234567",
        "https://example.test/records/1234",
        "https://example.test/records?record_id=one&record_id=two",
    ],
    ids=["hex-identifier", "numeric-identifier", "repeated-query-argument"],
)
def test_identifier_routes_and_repeated_query_arguments_are_excluded(url):
    """Identifier paths and repeated query keys are excluded without reading bodies."""
    capture, connection = _login_listener()

    _send_request(capture, url)
    _complete_request(capture)

    assert capture.capture.discovery.entries == []
    connection.call.assert_not_called()


def test_finish_exports_only_the_upstream_contract_and_sanitized_evidence(monkeypatch):
    """Finishing passes sanitized HAR to inference and exports its contract with bounded evidence files."""
    capture, _ = _login_listener()

    _send_request(capture, "https://example.test/records?record_id=private-id")
    _complete_request(capture)
    expected_definition = {
        "openapi": "3.1.0",
        "info": {"title": "Records", "version": "1"},
        "paths": {"/records": {"get": {"responses": {"200": {"description": "Observed"}}}}},
    }
    observed_inference_inputs = []

    def infer(sanitized_har):
        """Record the exact input passed to inference and return a known converter result."""
        observed_inference_inputs.append(sanitized_har)
        return expected_definition, {"backend": "har2sdk", "version": "0.6.15"}

    monkeypatch.setattr("website_client.login_capture.infer_har", infer)

    result = capture.finish()

    assert result.definition["paths"]["/records"]["get"]["operationId"] == "get_records"
    assert set(result.evidence) == {"capture.har", "inference.json"}
    assert observed_inference_inputs == [result.evidence["capture.har"]]
    assert "private-" not in observed_inference_inputs[0]


def _login_listener():
    """Pair a capture listener with a mock browser that returns identifiable private values."""
    connection = Mock()
    connection.call.return_value = {"body": json.dumps({"id": "private-id", "subject": "private-subject"})}
    session = SimpleNamespace(_origin=("example.test", 443), _connection=connection)
    return LoginCapture(session), connection


def _send_request(capture, url, method="GET", identifier="one"):
    """Deliver a browser fetch event before any response or body is available."""
    capture.event(
        "Network.requestWillBeSent",
        {
            "requestId": identifier,
            "documentURL": "https://example.test/app",
            "type": "Fetch",
            "request": {"url": url, "method": method},
            "timestamp": 0,
            "wallTime": 1,
        },
    )


def _complete_request(capture, status=200):
    """Finish the default request with a JSON response and a matching browser request ID."""
    capture.event(
        "Network.responseReceived",
        {
            "requestId": "one",
            "response": {
                "status": status,
                "mimeType": "application/json",
                "protocol": "h2",
            },
        },
    )
    capture.event("Network.loadingFinished", {"requestId": "one", "timestamp": 1})
