"""Check application-owned refresh reads without contacting a browser or website."""

import json
from unittest.mock import MagicMock, Mock

import httpx
import pytest

from website_client.browser import BrowserError
from website_client.session_http import BrowserLoginTransport

ENDPOINT = "https://api.example.test/graphql"
DOCUMENT = "https://app.example.test/records?profile=employee"
PAYLOAD = {"query": "query ListRecords { records { id } }", "variables": {}}


def attach_native_reader(
    monkeypatch: pytest.MonkeyPatch,
    *,
    response_fields: dict[str, bool] | None = None,
    status: int = 200,
    body: str | None = None,
    decoy: bool = False,
    operation_routing: bool = False,
    actual_status: int | None = None,
    late_status: bool = False,
    document_url: str = DOCUMENT,
    api_endpoint: str = ENDPOINT,
    recorded_payload: dict[str, object] = PAYLOAD,
) -> tuple[BrowserLoginTransport, Mock, Mock, MagicMock]:
    """Attach a fake selected tab that emits its own fresh request during GET navigation.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        response_fields: Chrome response flags that identify cached or service-worker results.
        status: HTTP status reported for the matching response.
        body: Optional replacement response body for the native read.
        decoy: Whether Chrome emits a nonmatching request before the selected request.
        operation_routing: Whether the endpoint URL and JSON body include the operation name.
        actual_status: HTTP status reported by Chrome in a separate response event.
        late_status: Whether the separate status event arrives after the main response event.
        document_url: URL of the synthetic application document.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        recorded_payload: JSON body expected for the recorded query.
    """
    connection = Mock()
    connection.on_event = None
    session = MagicMock()
    session._connection = connection
    state = {"loader": "old"}
    actual_payload = {**recorded_payload, "operationName": "ListRecords"} if operation_routing else recorded_payload
    actual_endpoint = api_endpoint + "?operationName=ListRecords" if operation_routing else api_endpoint

    def call(method: str, params: dict[str, str] | None = None) -> dict[str, object]:
        """Emulate document navigation, actual network events and bounded response retrieval.

        Args:
            method: Browser control command the fixture emulates.
            params: Parameters Chrome receives for this control command.
        """
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main", "loaderId": state["loader"], "url": document_url}}}
        if method == "Page.navigate":
            assert params is not None
            assert params["url"] == document_url
            state["loader"] = "new"
            emit = connection.on_event
            request = {"url": actual_endpoint, "method": "POST", "postData": json.dumps(actual_payload), "headers": {"authorization": "never-copy"}}
            if decoy:
                emit("Network.requestWillBeSent", {"requestId": "decoy", "frameId": "main", "loaderId": "new", "request": {**request, "method": "GET"}})
                emit("Network.responseReceived", {"requestId": "decoy", "response": {"url": api_endpoint, "status": 200}})
                emit("Network.loadingFinished", {"requestId": "decoy", "encodedDataLength": 10})
            emit("Network.requestWillBeSent", {"requestId": "match", "frameId": "main", "loaderId": "new", "request": request})
            response = {
                "url": actual_endpoint,
                "status": status,
                "headers": {"content-type": "application/json", "set-cookie": "never-export", "x-role": "never-export"},
                **(response_fields or {}),
            }
            if actual_status is not None and not late_status:
                emit("Network.responseReceivedExtraInfo", {"requestId": "match", "statusCode": actual_status})
            emit("Network.responseReceived", {"requestId": "match", "response": response, "hasExtraInfo": actual_status is not None})
            emit("Network.loadingFinished", {"requestId": "match", "encodedDataLength": 10})
            return {"frameId": "main", "loaderId": "new"}
        if method == "Network.getResponseBody":
            assert params == {"requestId": "match"}
            return {"body": body or '{"data":{"records":[{"id":"fresh"}]}}', "base64Encoded": False}
        return {}

    if late_status:
        connection.pump.side_effect = lambda **_: connection.on_event("Network.responseReceivedExtraInfo", {"requestId": "match", "statusCode": actual_status})
    connection.call.side_effect = call
    constructor = Mock(return_value=session)
    monkeypatch.setattr("website_client.session_http.AttachedBrowserSession", constructor)
    transport = BrowserLoginTransport.attach(api_endpoint, "POST", login_url=document_url, profile_directory="/unused", read_from_page=True)
    return transport, constructor, connection, session


def test_native_read_observes_before_get_navigation_and_never_copies_headers(
    monkeypatch: pytest.MonkeyPatch, *, api_endpoint: str = ENDPOINT, recorded_payload: dict[str, object] = PAYLOAD
) -> None:
    """A generated request gets only the selected new document's exact fresh response.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        recorded_payload: JSON body expected for the recorded query.
    """
    transport, constructor, connection, session = attach_native_reader(monkeypatch, decoy=True)
    assert constructor.call_args.args[2] is None

    with transport:
        response = transport.handle_request(httpx.Request("POST", api_endpoint, json=recorded_payload))
        assert response.json() == {"data": {"records": [{"id": "fresh"}]}}
        assert transport._headers == {}
        assert "set-cookie" not in response.headers
        assert "x-role" not in response.headers
        assert connection.on_event is None
        with pytest.raises(BrowserError, match="one request"):
            transport.handle_request(httpx.Request("POST", api_endpoint, json=recorded_payload))

    methods = [item.args[0] for item in connection.call.call_args_list]
    assert methods.count("Page.navigate") == 1
    assert "Runtime.callFunctionOn" not in methods
    session.close.assert_called_once()


@pytest.mark.parametrize("response_fields", [{"fromServiceWorker": True}, {"fromDiskCache": True}, {"fromPrefetchCache": True}])
def test_native_read_rejects_cached_and_service_worker_results(
    monkeypatch: pytest.MonkeyPatch, response_fields: dict[str, bool], *, api_endpoint: str = ENDPOINT, recorded_payload: dict[str, object] = PAYLOAD
) -> None:
    """Cached responses cannot claim to be a fresh backend read.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        response_fields: Chrome response flags that identify cached or service-worker results.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        recorded_payload: JSON body expected for the recorded query.
    """
    transport, _, connection, _ = attach_native_reader(monkeypatch, response_fields=response_fields)

    with transport, pytest.raises(BrowserError, match="fresh|cache|worker"):
        transport.handle_request(httpx.Request("POST", api_endpoint, json=recorded_payload))

    assert not any(item.args[0] == "Network.getResponseBody" for item in connection.call.call_args_list)


@pytest.mark.parametrize("status", [302, 401, 403, 500])
def test_native_read_rejects_failed_matching_response_immediately(
    monkeypatch: pytest.MonkeyPatch, status: int, *, api_endpoint: str = ENDPOINT, recorded_payload: dict[str, object] = PAYLOAD
) -> None:
    """A matched denial or redirect stops without waiting for another refresh or retry.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        status: HTTP status reported for the matching response.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        recorded_payload: JSON body expected for the recorded query.
    """
    transport, _, connection, _ = attach_native_reader(monkeypatch, status=status)

    with transport, pytest.raises(BrowserError, match="successful|status|redirect"):
        transport.handle_request(httpx.Request("POST", api_endpoint, json=recorded_payload))
    connection.pump.assert_not_called()


@pytest.mark.parametrize("payload", [{"query": "mutation { change }"}, {"query": "query Read($id: ID!) { record(id: $id) { id } }", "variables": {"id": "x"}}])
def test_native_read_rejects_writes_and_arguments_before_navigation(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, str | dict[str, str]], *, api_endpoint: str = ENDPOINT
) -> None:
    """Only parameterless GraphQL queries may ask the application view to refresh.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        payload: Mutation or parameterized query that must fail before navigation.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
    """
    transport, _, connection, _ = attach_native_reader(monkeypatch)

    with transport, pytest.raises(BrowserError, match="read|parameterless"):
        transport.handle_request(httpx.Request("POST", api_endpoint, json=payload))

    assert not any(item.args[0] == "Page.navigate" for item in connection.call.call_args_list)


def test_native_read_timeout_has_no_fetch_fallback(
    monkeypatch: pytest.MonkeyPatch, *, api_endpoint: str = ENDPOINT, recorded_payload: dict[str, object] = PAYLOAD
) -> None:
    """A view without an observed completion consumes permission and leaves no listener.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        recorded_payload: JSON body expected for the recorded query.
    """
    transport, _, connection, _ = attach_native_reader(monkeypatch)

    with transport, pytest.raises(BrowserError, match="No matching fresh"):
        transport.handle_request(httpx.Request("POST", api_endpoint, json=recorded_payload), request_timeout_seconds=0)

    assert connection.on_event is None
    assert not any(item.args[0].startswith(("Fetch.", "Runtime.")) for item in connection.call.call_args_list)


def test_native_read_checks_response_size_before_returning_data(
    monkeypatch: pytest.MonkeyPatch, *, api_endpoint: str = ENDPOINT, recorded_payload: dict[str, object] = PAYLOAD
) -> None:
    """The native response follows the same bounded decoded-body policy as direct fetch.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        recorded_payload: JSON body expected for the recorded query.
    """
    transport, _, connection, _ = attach_native_reader(monkeypatch, body="x" * 25)

    with transport, pytest.raises(BrowserError, match="size limit|8 MiB"):
        transport.handle_request(httpx.Request("POST", api_endpoint, json=recorded_payload), max_response_body_bytes=16)

    assert connection.on_event is None


def test_native_read_rejects_another_endpoint_on_the_same_origin(
    monkeypatch: pytest.MonkeyPatch, *, api_endpoint: str = ENDPOINT, recorded_payload: dict[str, object] = PAYLOAD
) -> None:
    """The opt-in cannot refresh the view for a different URL on the configured API host.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        recorded_payload: JSON body expected for the recorded query.
    """
    transport, _, connection, _ = attach_native_reader(monkeypatch)

    with transport, pytest.raises(BrowserError, match="exact configured endpoint"):
        transport.handle_request(httpx.Request("POST", api_endpoint + "/other", json=recorded_payload))

    assert not any(item.args[0] == "Page.navigate" for item in connection.call.call_args_list)


def test_native_read_accepts_only_the_generated_operation_name_routing(
    monkeypatch: pytest.MonkeyPatch, *, api_endpoint: str = ENDPOINT, recorded_payload: dict[str, object] = PAYLOAD
) -> None:
    """A base-endpoint attachment matches the full operation-routed wire URL and body.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        recorded_payload: JSON body expected for the recorded query.
    """
    transport, _, connection, _ = attach_native_reader(monkeypatch, operation_routing=True)
    request = httpx.Request("POST", api_endpoint + "?operationName=ListRecords", json={**recorded_payload, "operationName": "ListRecords"})

    with transport:
        response = transport.handle_request(request)

    assert response.json() == {"data": {"records": [{"id": "fresh"}]}}
    assert any(item.args[0] == "Network.getResponseBody" for item in connection.call.call_args_list)


@pytest.mark.parametrize("query", ["operationName=Other", "operationName=ListRecords&profile=admin", "operationName=ListRecords&operationName=ListRecords"])
def test_native_read_rejects_unrelated_or_ambiguous_routing_parameters(
    monkeypatch: pytest.MonkeyPatch, query: str, *, api_endpoint: str = ENDPOINT, recorded_payload: dict[str, object] = PAYLOAD
) -> None:
    """Operation routing cannot authorize profile arguments, another operation or duplicate names.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        query: Query string appended to the recorded GraphQL endpoint.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        recorded_payload: JSON body expected for the recorded query.
    """
    transport, _, connection, _ = attach_native_reader(monkeypatch)

    with transport, pytest.raises(BrowserError, match="exact configured endpoint"):
        transport.handle_request(httpx.Request("POST", api_endpoint + "?" + query, json={**recorded_payload, "operationName": "ListRecords"}))

    assert not any(item.args[0] == "Page.navigate" for item in connection.call.call_args_list)


@pytest.mark.parametrize("actual_status", [200, 304])
@pytest.mark.parametrize("late_status", [False, True])
def test_native_read_requires_successful_actual_status_without_revalidated_cache(
    monkeypatch: pytest.MonkeyPatch, actual_status: int, late_status: bool, *, api_endpoint: str = ENDPOINT, recorded_payload: dict[str, object] = PAYLOAD
) -> None:
    """Chrome's presented status 200 cannot hide a cached body revalidated with HTTP 304.

    Args:
        monkeypatch: Substitutes a fake attached browser session and restores runtime settings.
        actual_status: HTTP status reported by Chrome in a separate response event.
        late_status: Whether the separate status event arrives after the main response event.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        recorded_payload: JSON body expected for the recorded query.
    """
    transport, _, connection, _ = attach_native_reader(monkeypatch, actual_status=actual_status, late_status=late_status)

    with transport:
        if actual_status == 304:
            with pytest.raises(BrowserError, match="cache revalidation"):
                transport.handle_request(httpx.Request("POST", api_endpoint, json=recorded_payload))
        else:
            response = transport.handle_request(httpx.Request("POST", api_endpoint, json=recorded_payload))
            assert response.json() == {"data": {"records": [{"id": "fresh"}]}}
    assert connection.on_event is None
