"""The login listener must never pair a same-origin request with a redirected body."""

import json
from typing import TypedDict
from unittest.mock import Mock

import pytest

from website_client.browser import BrowserSession
from website_client.login_capture import LoginCapture


def test_redirect_cannot_attach_cross_origin_response_to_allowed_request() -> None:
    """A redirect to another origin discards the pending login read without fetching its body."""
    capture, connection = _login_listener()

    _send_request(capture, "https://example.test/records?record_id=private-id")
    assert set(capture.capture.pending) == {"one"}, "The same-origin request must be pending before the redirect."

    _send_request(capture, "https://external.test/records")
    assert capture.capture.pending == {}, "Reusing the request ID at a different origin must drop the original pending request."

    _complete_request(capture)

    assert capture.capture.discovery.entries == [], "The excluded redirect must leave no HAR entry behind."
    connection.call.assert_not_called()


def test_login_capture_retains_query_names_and_response_fields_without_values() -> None:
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
def test_login_write_and_external_reads_are_never_retained(url: str, method: str) -> None:
    """Login writes and foreign reads produce no entries or response-body requests.

    Args:
        url: Address of the login request or the foreign API.
        method: HTTP method to use in the request event.
    """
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
def test_identifier_routes_and_repeated_query_arguments_are_excluded(url: str) -> None:
    """Identifier paths and repeated query keys are excluded without reading bodies.

    Args:
        url: Synthetic URL with an identifier in the path or a repeated query key.
    """
    capture, connection = _login_listener()

    _send_request(capture, url)
    _complete_request(capture)

    assert capture.capture.discovery.entries == []
    connection.call.assert_not_called()


class _ConverterInfo(TypedDict):
    """Title and version of the synthetic OpenAPI document."""

    title: str
    version: str


class _ConverterResponse(TypedDict):
    """Description of the successful response in the synthetic OpenAPI document."""

    description: str


class _ConverterOperation(TypedDict):
    """Synthetic read responses keyed by HTTP status string."""

    responses: dict[str, _ConverterResponse]


class _ConverterPath(TypedDict):
    """The sole operation on the synthetic route is a GET."""

    get: _ConverterOperation


class _ConverterDefinition(TypedDict):
    """Synthetic OpenAPI candidate with version, metadata and routes by path."""

    openapi: str
    info: _ConverterInfo
    paths: dict[str, _ConverterPath]


class _DiagnosticReason(TypedDict):
    """Generic reason reported for one converter diagnostic."""

    reason: str


class _ConverterReport(TypedDict):
    """Name, version and generic diagnostic reasons supplied by HAR inference."""

    backend: str
    version: str
    warnings: list[_DiagnosticReason]
    leaks: list[_DiagnosticReason]


def test_finish_exports_only_the_upstream_contract_and_sanitized_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Finishing passes sanitized HAR to inference and returns its contract with capture evidence.

    Args:
        monkeypatch: Replaces the HAR inference function with a controlled converter.
    """
    capture, _ = _login_listener()
    converter_definition: _ConverterDefinition = {
        "openapi": "3.1.0",
        "info": {"title": "Records", "version": "1"},
        "paths": {"/records": {"get": {"responses": {"200": {"description": "Observed"}}}}},
    }
    converter_report: _ConverterReport = {
        "backend": "har2sdk",
        "version": "0.6.15",
        "warnings": [{"reason": "upstream_inference_warning"}],
        "leaks": [],
    }
    observed_inference_inputs: list[str] = []

    def infer(sanitized_har: str) -> tuple[_ConverterDefinition, _ConverterReport]:
        """Record the inference input and return the predefined specification and report.

        Args:
            sanitized_har: Serialized HAR passed to the inference function.

        Returns:
            The OpenAPI document with a successful GET at /records, followed by
            the converter name, version, warning reasons and leak reasons.
        """
        observed_inference_inputs.append(sanitized_har)
        return converter_definition, converter_report

    monkeypatch.setattr("website_client.login_capture.infer_har", infer)

    _send_request(capture, "https://example.test/records?record_id=private-id")
    _complete_request(capture)
    result = capture.finish()

    assert result.definition is not None, "The sanitized JSON read must have an inferred definition."
    assert result.definition["paths"]["/records"]["get"]["operationId"] == "get_records"
    assert set(result.evidence) == {"capture.har", "inference.json"}
    assert observed_inference_inputs == [result.evidence["capture.har"]]
    assert json.loads(result.evidence["inference.json"]) == converter_report
    assert all("private-" not in evidence for evidence in result.evidence.values())


def _login_listener() -> tuple[LoginCapture, Mock]:
    """Return the login listener and its mock browser connection.

    The connection supplies synthetic private values and records body requests
    so tests can verify which values and requests the listener retains.
    """
    connection = Mock()
    connection.call.return_value = {"body": json.dumps({"id": "private-id", "subject": "private-subject"})}
    session = Mock(spec=BrowserSession, _origin=("example.test", 443), _connection=connection)
    return LoginCapture(session), connection


def _send_request(capture: LoginCapture, url: str, method: str = "GET", identifier: str = "one") -> None:
    """Deliver a browser fetch event before any response or body is available.

    Args:
        capture: Login listener receiving the event.
        url: Destination of the synthetic request.
        method: HTTP method sent by the page.
        identifier: Browser request ID used for the remaining events.
    """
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


def _complete_request(capture: LoginCapture, status: int = 200) -> None:
    """Finish the default request with a matching JSON response.

    Args:
        capture: Login listener receiving both subsequent events.
        status: HTTP status to send with the response metadata.
    """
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
