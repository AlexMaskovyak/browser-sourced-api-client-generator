"""Keep normal page reads scoped, document-bound and bounded without navigation fallback."""

import base64
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from website_client.browser import BrowserError
from website_client.session_http import BrowserLoginTransport

ENDPOINT = "https://api.example.test/graphql"
APPLICATION = "https://app.example.test/home"


@pytest.mark.parametrize(
    ("payload", "expected_read"),
    [
        ({"query": "query Read { status }"}, True),
        ({"query": "query Read { status } mutation Change { update }", "operationName": "Read"}, True),
        ({"query": "query Read { status } mutation Change { update }", "operationName": "Change"}, False),
        ({"query": "mutation QueryRead { update }"}, False),
        ({"query": "ordinary customer search"}, False),
        ({"name": "ordinary REST write"}, False),
    ],
)
def test_post_read_classification_uses_selected_graphql_operation(
    payload: dict[str, str], expected_read: bool, *, application_url: str = APPLICATION, api_endpoint: str = ENDPOINT
) -> None:
    """POST operation syntax and selection determine query versus mutation, independent of its name.

    Args:
        payload: POST body with a GraphQL operation, ambiguous syntax or ordinary HTTP input.
        expected_read: Whether the selected operation is expected to be read-only.
        application_url: URL of the fixture's signed-in application page.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
    """
    transport = BrowserLoginTransport(api_endpoint, "POST", application_url)
    request = httpx.Request("POST", api_endpoint, json=payload)

    assert transport._is_page_read(request, request.content) is expected_read


def prepare_page_transport(
    result: dict[str, object] | None = None,
    *,
    frame_url: str = APPLICATION,
    isolated_origin: str = "https://app.example.test",
    api_endpoint: str = ENDPOINT,
    application_url: str = APPLICATION,
) -> tuple[BrowserLoginTransport, SimpleNamespace, list[tuple[str, dict[str, Any]]], httpx.Request]:
    """Provide a pinned isolated-world result without creating a new page or intercepting traffic.

    Args:
        result: Fetch result the simulated page returns.
        frame_url: URL of the main frame reported by the browser.
        isolated_origin: Origin reported by the document that would run the fetch.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        application_url: Recorded sign-in URL, independent of the current frame under test.
    """
    if result is None:
        result = {"status": 200, "headers": [["content-type", "application/json"]], "body": base64.b64encode(b'{"data":{"status":"current"}}').decode()}
    commands = []

    def call(method: str, arguments: dict[str, Any] | None = None) -> dict[str, object]:
        """Return only the document metadata and fixed fetch state for each control command.

        Args:
            method: Browser control command the transport sent to the fake session.
            arguments: Parameters sent with the browser control command.
        """
        arguments = arguments or {}
        commands.append((method, arguments))
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "original-frame", "url": frame_url}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 12}
        if method == "Runtime.callFunctionOn":
            action = arguments["arguments"][0]["value"]
            if action == "create":
                return {"result": {"objectId": "original-document-object"}}
            value = {"origin": isolated_origin} if action == "context" else result if action == "poll" else True
            return {"result": {"value": value}}
        return {}

    connection = SimpleNamespace(call=Mock(side_effect=call), pump=Mock())
    session = SimpleNamespace(_url=application_url, _connection=connection, _check=Mock(), _context=Mock())
    transport = BrowserLoginTransport.for_session(session, api_endpoint, "POST")
    request = httpx.Request("POST", api_endpoint, json={"query": "query Read { status }"})
    return transport, session, commands, request


def test_read_uses_pinned_original_document_and_omits_browser_headers() -> None:
    """Typed application headers reach isolated fetch while browser-managed defaults remain native."""
    transport, session, commands, request = prepare_page_transport()
    transport._headers = {"x-csrf-token": "synthetic-value", "referer": "https://unapproved.test"}
    request.headers.update({"Origin": "https://unapproved.test", "Sec-Fetch-Site": "none", "Accept-Encoding": "gzip", "User-Agent": "injected"})

    response = transport.handle_request(request)

    assert response.json() == {"data": {"status": "current"}}
    session._context.new_page.assert_not_called()
    world = next(arguments for method, arguments in commands if method == "Page.createIsolatedWorld")
    assert world["frameId"] == "original-frame"
    assert "grantUniveralAccess" not in world
    calls = [arguments for method, arguments in commands if method == "Runtime.callFunctionOn"]
    assert all(arguments["objectId"] == "original-document-object" for arguments in calls if "objectId" in arguments)
    supplied = next(arguments["arguments"][1]["value"] for arguments in calls if arguments["arguments"][0]["value"] == "start")
    assert supplied["headers"] == {"x-csrf-token": "synthetic-value", "content-type": "application/json"}
    assert base64.b64decode(supplied["body"]) == request.content
    assert any(method == "Runtime.releaseObject" for method, _arguments in commands)
    assert not any(method.startswith("Fetch.") for method, _arguments in commands)


@pytest.mark.parametrize(("frame_url", "isolated_origin"), [("https://foreign.test/home", "https://app.example.test"), (APPLICATION, "https://foreign.test")])
def test_replacement_origin_is_rejected_before_supplied_headers(frame_url: str, isolated_origin: str) -> None:
    """A foreign main frame or changed isolated document receives no credential-bearing read arguments.

    Args:
        frame_url: URL of the main frame reported by the browser.
        isolated_origin: Origin reported by the document that would run the fetch.
    """
    transport, _session, commands, request = prepare_page_transport(frame_url=frame_url, isolated_origin=isolated_origin)

    with pytest.raises(BrowserError, match="changed origin"):
        transport.handle_request(request)

    assert not any(len(arguments.get("arguments", [])) > 1 for method, arguments in commands if method == "Runtime.callFunctionOn")
    assert not any(method.startswith("Fetch.") for method, _arguments in commands)


def test_browser_fetch_denial_consumes_permission_without_fallback() -> None:
    """A rejected normal fetch has no navigation fallback and the one-request permission stays consumed."""
    transport, session, commands, request = prepare_page_transport({"error": "fetch_failed"})

    with pytest.raises(BrowserError, match="blocked or failed"):
        transport.handle_request(request)
    with pytest.raises(BrowserError, match="one request"):
        transport.handle_request(request)

    starts = [arguments for method, arguments in commands if method == "Runtime.callFunctionOn" and arguments["arguments"][0]["value"] == "start"]
    assert len(starts) == 1
    session._context.new_page.assert_not_called()
    assert not any(method.startswith("Fetch.") for method, _arguments in commands)


def test_page_read_cancellation_aborts_pinned_fetch_and_releases_object() -> None:
    """User cancellation aborts the page read without leaving its isolated remote object or retrying."""
    transport, session, commands, request = prepare_page_transport({"pending": True})
    session._check.side_effect = [None, KeyboardInterrupt()]

    with pytest.raises(KeyboardInterrupt):
        transport.handle_request(request)

    assert any(method == "Runtime.callFunctionOn" and arguments["arguments"][0]["value"] == "cancel" for method, arguments in commands)
    assert any(method == "Runtime.releaseObject" for method, _arguments in commands)
    assert transport._page_read_object is None


@pytest.mark.parametrize("result", [{"error": "response_too_large"}, {"status": 200, "headers": [], "body": "AAAA" * 8}])
def test_page_read_enforces_stream_and_encoded_response_limits(result: dict[str, object]) -> None:
    """Both a browser streaming overflow and an oversized serialized result fail before response decoding.

    Args:
        result: Fetch result the simulated page returns.
    """
    transport, _session, _commands, request = prepare_page_transport(result)

    with pytest.raises(BrowserError, match="(8 MiB|Encoded browser response)"):
        transport.handle_request(request, max_base64_response_characters=16)


def test_page_read_timeout_aborts_without_navigation() -> None:
    """A timed-out page read aborts its original fetch and does not send another request path."""
    transport, _session, commands, request = prepare_page_transport({"pending": True})

    with pytest.raises(BrowserError, match="timed out"):
        transport.handle_request(request, request_timeout_seconds=0)

    assert any(method == "Runtime.callFunctionOn" and arguments["arguments"][0]["value"] == "cancel" for method, arguments in commands)
    assert not any(method.startswith("Fetch.") for method, _arguments in commands)


@pytest.mark.parametrize(
    "text",
    [
        "query Read { status } query Other { status }",
        "subscription Read { event }",
        "query Read { " + " ".join("field" + str(index) for index in range(20_001)) + " }",
    ],
)
def test_ambiguous_unsupported_or_over_budget_graphql_never_uses_write_navigation(text: str, *, api_endpoint: str = ENDPOINT) -> None:
    """Unknown selection, subscriptions and parser limits reject GraphQL without falling back to navigation.

    Args:
        text: GraphQL document containing the unsupported or ambiguous operation.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
    """
    transport, session, commands, _request = prepare_page_transport()
    request = httpx.Request("POST", api_endpoint, json={"query": text})

    with pytest.raises(BrowserError):
        transport.handle_request(request)

    assert commands == []
    session._context.new_page.assert_not_called()


@pytest.mark.parametrize("payload", [{"query": "ordinary text"}, {"query": "mutation Change { update }"}, {}])
def test_known_query_metadata_fails_closed_on_unusable_or_mismatched_body(payload: dict[str, str], *, api_endpoint: str = ENDPOINT) -> None:
    """Trusted generated query metadata rejects malformed payloads and mutation substitutions before browser activity.

    Args:
        payload: Malformed or conflicting JSON body supplied with generated query metadata.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
    """
    transport, session, commands, _request = prepare_page_transport()
    request = httpx.Request("POST", api_endpoint, json=payload, extensions={"website_client_operation_kind": "query"})

    with pytest.raises(BrowserError):
        transport.handle_request(request)

    assert commands == []
    session._context.new_page.assert_not_called()


@pytest.mark.parametrize("payload", [{"query": "query Read { status }"}, {"operationName": "ordinary value", "query": "invalid"}])
@pytest.mark.parametrize("metadata_owner", ["transport", "request"])
def test_known_http_post_remains_a_write_even_with_graphql_looking_fields(
    payload: dict[str, str], metadata_owner: str, *, application_url: str = APPLICATION, api_endpoint: str = ENDPOINT
) -> None:
    """Trusted OpenAPI metadata keeps ordinary query and operationName inputs on the confirmed HTTP write path.

    Args:
        payload: Ordinary HTTP JSON with fields that resemble a GraphQL document.
        metadata_owner: Whether the transport or the request supplies the HTTP operation kind.
        application_url: URL of the fixture's signed-in application page.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
    """
    transport = BrowserLoginTransport(api_endpoint, "POST", application_url, operation_kind="http" if metadata_owner == "transport" else None)
    extensions = {"website_client_operation_kind": "http"} if metadata_owner == "request" else {}
    request = httpx.Request("POST", api_endpoint, json=payload, extensions=extensions)

    assert transport._is_page_read(request, request.content) is False


@pytest.mark.parametrize("value", [[], {}, True, 7, "private-invalid-kind"])
@pytest.mark.parametrize("entry_point", ["constructor", "shared_session", "request_extension"])
def test_invalid_operation_kind_types_fail_with_bounded_errors(
    value: object, entry_point: str, *, application_url: str = APPLICATION, api_endpoint: str = ENDPOINT
) -> None:
    """All operation-kind input boundaries reject wrong types or names without echoing data or sending requests.

    Args:
        value: Malformed value supplied as the operation kind.
        entry_point: Boundary through which the invalid operation kind enters.
        application_url: URL of the fixture's signed-in application page.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
    """
    transport, session, commands, request = prepare_page_transport()

    with pytest.raises(BrowserError) as error:
        if entry_point == "constructor":
            BrowserLoginTransport(api_endpoint, "POST", application_url, operation_kind=value)
        elif entry_point == "shared_session":
            BrowserLoginTransport.for_session(session, api_endpoint, "POST", operation_kind=value)
        else:
            request.extensions["website_client_operation_kind"] = value
            transport.handle_request(request)

    assert "private" not in str(error.value)
    assert commands == []


def test_duplicate_selected_operation_names_are_rejected_before_browser_activity(*, api_endpoint: str = ENDPOINT) -> None:
    """Two same-name GraphQL definitions remain ambiguous despite their different source locations.

    Args:
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
    """
    transport, session, commands, _request = prepare_page_transport()
    request = httpx.Request("POST", api_endpoint, json={"query": "query Read { first } query Read { second }", "operationName": "Read"})

    with pytest.raises(BrowserError):
        transport.handle_request(request)

    assert commands == []
    session._context.new_page.assert_not_called()


def test_normal_page_read_still_rejects_the_blank_exploration_document() -> None:
    """Normal generated reads require the approved application document even though separate schema probes use a blank stage."""
    transport, session, commands, request = prepare_page_transport(frame_url="about:blank")

    with pytest.raises(BrowserError):
        transport.handle_request(request)

    assert [method for method, _arguments in commands] == ["Page.getFrameTree"]
    session._context.new_page.assert_not_called()
