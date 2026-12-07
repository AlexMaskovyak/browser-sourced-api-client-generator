import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from graphql import parse

from website_client.browser import BrowserError
from website_client.cli import main
from website_client.self_discovery import MAX_AUTH_ORIGINS, DiscoveryObserver, SelfDiscovery, schema_url, validate_settings
from website_client.session_http import BrowserLoginTransport


@pytest.mark.parametrize(
    "href",
    [
        "https://other.test/openapi.json",
        "/openapi.json?token=secret",
        "/logout",
        "/login/openapi.json",
        "http://example.test/openapi.json",
        "/orders/7",
        "https://user:secret@example.test/openapi.json",
    ],
)
def test_unrelated_or_credential_bearing_links_are_not_probed(href):
    """Foreign, sensitive, insecure, or unrelated links are rejected as schema probe targets."""
    assert schema_url("https://example.test/app", href) is None


def test_same_origin_schema_links_are_resolved():
    """A relative schema link resolves against its same-origin documentation page."""
    assert schema_url("https://example.test/docs/", "openapi.yaml") == "https://example.test/docs/openapi.yaml"


def test_observer_collects_session_headers_before_collecting_graphql_candidates() -> None:
    """Before discovery starts, a GraphQL request supplies headers only for its API origin."""
    observer = DiscoveryObserver("https://example.test/app")
    endpoint = "https://api.example.test/graphql"
    expected_headers = {("api.example.test", 443): {"authorization": "fixture-token"}}

    _observe_graphql_request(observer, endpoint, headers={"Authorization": "fixture-token"})

    observed_endpoints = observer.graphql_endpoints
    stored_headers = observer.headers
    assert not observed_endpoints, f"Expected no candidates before discovery, got {observed_endpoints!r}"
    assert stored_headers == expected_headers, "Expected the API origin's authorization header before discovery"


def test_active_observer_ignores_requests_from_a_foreign_document() -> None:
    """An unrelated document supplies neither a GraphQL candidate nor session headers."""
    observer = DiscoveryObserver("https://example.test/app")
    observer.discovering = True
    endpoint = "https://api.example.test/graphql"

    _observe_graphql_request(observer, endpoint, headers={"Authorization": "fixture-token"}, document_url="https://sso.test")

    observed_endpoints = observer.graphql_endpoints
    stored_headers = observer.headers
    assert not observed_endpoints, f"Expected no candidates from a foreign document, got {observed_endpoints!r}"
    assert not stored_headers, f"Expected no header origins from a foreign document, got {list(stored_headers)!r}"


def test_active_observer_keeps_only_the_endpoint_and_allowed_headers() -> None:
    """An observed GraphQL GET keeps the query-free URL and excludes the cookie."""
    observer = DiscoveryObserver("https://example.test/app")
    observer.discovering = True
    expected_endpoint = "https://api.example.test/graphql"
    expected_headers = {("api.example.test", 443): {"authorization": "fixture-token"}}
    private_query_value = "do-not-store"
    request = {
        "url": f"{expected_endpoint}?query=query%20Probe%20%7B__typename%7D&private={private_query_value}",
        "method": "GET",
        "headers": {"Authorization": "fixture-token", "Cookie": "fixture-cookie"},
    }

    _observe_request(observer, request)

    observed_endpoints = observer.graphql_endpoints
    stored_headers = observer.headers
    assert observed_endpoints == [expected_endpoint], "Expected the GraphQL URL without its query string"
    assert stored_headers == expected_headers, "Expected only the authorization header scoped to the API origin"
    assert private_query_value not in repr(vars(observer)), "Expected the observer to discard the private query value"


def test_clearing_observer_erases_headers_and_keeps_graphql_candidates() -> None:
    """Clearing session headers leaves the collected GraphQL endpoint available."""
    observer = DiscoveryObserver("https://example.test/app")
    endpoint = "https://api.example.test/graphql"
    observer.headers[("api.example.test", 443)] = {"authorization": "fixture-token"}
    observer.graphql_endpoints.append(endpoint)

    observer.clear()

    observed_endpoints = observer.graphql_endpoints
    stored_headers = observer.headers
    assert not stored_headers, f"Expected clear to erase headers for all origins, got {list(stored_headers)!r}"
    assert observed_endpoints == [endpoint], "Expected clear to preserve the collected endpoint"


def test_headerless_origins_do_not_use_slots_needed_by_a_late_graphql_request() -> None:
    """A late GraphQL request supplies an endpoint and the only stored headers after headerless traffic."""
    observer = DiscoveryObserver("https://example.test/app")
    observer.discovering = True
    _observe_headerless_assets(observer)
    expected_endpoint = "https://api.example.test/graphql"
    expected_headers = {("api.example.test", 443): {"authorization": "fixture-token"}}

    _observe_graphql_request(observer, expected_endpoint, headers={"Authorization": "fixture-token"})

    observed_endpoints = observer.graphql_endpoints
    stored_headers = observer.headers
    assert observed_endpoints == [expected_endpoint], "Expected headerless traffic to leave the late GraphQL request discoverable"
    assert stored_headers == expected_headers, "Expected headerless assets to consume no header slots"


def test_full_header_store_still_allows_graphql_discovery_at_a_new_origin() -> None:
    """A full header store keeps its entries while discovery records the late GraphQL endpoint."""
    observer = DiscoveryObserver("https://example.test/app")
    observer.discovering = True
    expected_headers = _fill_header_store(observer)
    expected_endpoint = "https://late.example.test/graphql"
    private_query_value = "do-not-store"

    _observe_graphql_request(observer, f"{expected_endpoint}?private={private_query_value}", headers={"Authorization": "late-fixture-token"})

    observed_endpoints = observer.graphql_endpoints
    stored_headers = observer.headers
    assert observed_endpoints == [expected_endpoint], "Expected the late GraphQL endpoint without its query string even when header storage is full"
    assert stored_headers == expected_headers, "Expected a full header store to retain its original entries without saving the new origin"
    assert private_query_value not in repr(vars(observer)), "Expected the observer to discard the late request's private query value"


def _observe_headerless_assets(observer: DiscoveryObserver, *, header_origin_limit: int = MAX_AUTH_ORIGINS) -> None:
    """Send one more headerless asset request than the number of available origin slots.

    Args:
        observer: Observer that receives the synthetic GET requests.
        header_origin_limit: Number of origins the observer can store headers for.
    """
    for index in range(header_origin_limit + 1):
        _observe_request(observer, {"url": f"https://asset{index}.test/script.js", "method": "GET", "headers": {}})


def _fill_header_store(observer: DiscoveryObserver, *, header_origin_limit: int = MAX_AUTH_ORIGINS) -> dict[tuple[str, int], dict[str, str]]:
    """Send one authorization header per origin and return the expected header store.

    Args:
        observer: Observer that receives the synthetic GET requests.
        header_origin_limit: Number of distinct HTTPS origins to send.

    Returns:
        Mapping from each origin's host and port to its lowercase header name and value.
    """
    expected_headers = {}
    for index in range(header_origin_limit):
        host = f"api{index}.test"
        token = f"fixture-token-{index}"
        _observe_request(observer, {"url": f"https://{host}/data", "method": "GET", "headers": {"Authorization": token}})
        expected_headers[(host, 443)] = {"authorization": token}
    return expected_headers


def _observe_graphql_request(observer: DiscoveryObserver, url: str, *, headers: dict[str, str], document_url: str | None = None) -> None:
    """Send a POST with a synthetic GraphQL query to the observer.

    Args:
        observer: Observer that receives the request.
        url: Destination of the GraphQL request.
        headers: Request headers to include in the browser event.
        document_url: Page that initiated the request. Defaults to the observer's website URL.
    """
    request = {
        "url": url,
        "method": "POST",
        "headers": headers,
        "postData": json.dumps({"query": "query Probe { __typename }"}),
    }
    _observe_request(observer, request, document_url=document_url)


def _observe_request(observer: DiscoveryObserver, request: dict[str, object], *, document_url: str | None = None) -> None:
    """Deliver a synthetic Chrome request event to the observer.

    Args:
        observer: Observer that receives the event.
        request: Browser request fields, including its destination, method and headers.
        document_url: Page that initiated the request. Defaults to the observer's website URL.
    """
    initiating_url = observer.url if document_url is None else document_url
    observer.event("Network.requestWillBeSent", {"documentURL": initiating_url, "request": request})


def session():
    """Represent an authenticated browser on the fixture origin with an empty link list."""
    page = Mock()
    page.locator.return_value.count.return_value = 0
    return SimpleNamespace(
        _url="https://example.test/app",
        _origin=("example.test", 443),
        _page=page,
        _connection=Mock(),
        _check=lambda: None,
    )


def test_shared_transport_closes_only_its_own_request_resources():
    """Closing a shared transport clears its headers and session reference without closing the browser."""
    browser = session()
    browser.close = Mock()
    transport = BrowserLoginTransport.for_session(
        browser,
        "https://example.test/openapi.json",
        "GET",
        {"Authorization": "private-token", "Cookie": "forbidden"},
    )

    assert transport._headers == {"authorization": "private-token"}

    transport.close()

    browser.close.assert_not_called()
    assert transport._session is None
    assert transport._headers == {}


@pytest.mark.parametrize(
    "status,outcome,body",
    [
        (403, "unauthorized", {}),
        (302, "redirect_blocked", {}),
        (404, "not_found", {}),
        (200, "schema_unavailable", {"errors": [{"message": "private service error"}]}),
    ],
)
def test_unsuccessful_introspection_is_reported_without_inventing_schema(monkeypatch, status, outcome, body):
    """One read-only introspection probe reports its failure without schema or private error details."""
    requests = []

    def respond(request):
        """Record the outgoing probe and return the status and body supplied by the test."""
        requests.append(request)
        return httpx.Response(status, json=body)

    monkeypatch.setattr(
        BrowserLoginTransport,
        "for_session",
        lambda *_args: httpx.MockTransport(respond),
    )
    engine = SelfDiscovery(session(), DiscoveryObserver("https://example.test/app"))
    engine._probe("graphql", "https://example.test/graphql")

    assert engine.attempts[0]["outcome"] == outcome
    assert not engine.capture.discovery.definitions
    assert "private service error" not in json.dumps(engine.attempts)
    assert len(requests) == 1

    payload = json.loads(requests[0].content)

    assert all(item.operation.value == "query" for item in parse(payload["query"]).definitions if item.kind == "operation_definition")
    assert "__schema" in payload["query"]


def test_valid_download_uses_existing_openapi_validator(monkeypatch):
    """A valid downloaded OpenAPI fixture is accepted and recorded as a discovered definition."""
    fixture_path = Path(__file__).resolve().parents[1] / "fixtures/openapi.json"
    document = json.loads(fixture_path.read_text())
    monkeypatch.setattr(
        BrowserLoginTransport,
        "for_session",
        lambda *_args: httpx.MockTransport(lambda request: httpx.Response(200, json=document)),
    )
    engine = SelfDiscovery(session(), DiscoveryObserver("https://example.test/app"))
    engine._probe("definition", "https://example.test/openapi.json")

    assert engine.attempts[0]["outcome"] == "found"
    assert any(kind == "openapi" for kind, _digest in engine.capture.discovery.definitions)


def test_probe_limit_and_observer_cleanup(monkeypatch):
    """Discovery respects its probe budget, reports incomplete coverage, and clears observer state."""
    browser = session()
    observer = DiscoveryObserver(browser._url)
    origin_key = ("example.test", 443)
    observer.headers[origin_key] = {"authorization": "private"}
    engine = SelfDiscovery(browser, observer, max_probes=2, observe_seconds=1)
    monkeypatch.setattr(
        engine,
        "_probe",
        lambda kind, endpoint: engine.attempts.append({"kind": kind, "endpoint": endpoint}),
    )
    clock = iter([0, 2])
    monkeypatch.setattr("website_client.self_discovery.time.monotonic", lambda: next(clock))
    _result, report = engine.run()

    assert len(report["probes"]) == 2
    assert report["candidatesNotProbed"] > 0
    assert report["completeServiceCoverage"] is False
    assert origin_key not in observer.headers
    assert observer.discovering is False
    browser._page.reload.assert_called_once()


@pytest.mark.parametrize(
    "arguments",
    [
        ["--har", "input.har", "--auto"],
        ["--url", "https://example.test", "--max-probes", "2"],
        ["--url", "https://example.test", "--auto", "--max-probes", "0"],
        [
            "--url",
            "https://example.test",
            "--auto",
            "--graphql-endpoint",
            "https://example.test/graphql?token=secret",
        ],
    ],
)
def test_invalid_cli_combinations_fail_before_browser_launch(monkeypatch, tmp_path, arguments):
    """Invalid automatic discovery arguments return failure without constructing a browser."""
    factory = Mock(side_effect=AssertionError("Must validate before login"))
    monkeypatch.setattr("website_client.cli.BrowserSession", factory)
    exit_code = main(["discover", "--output", str(tmp_path / "new"), *arguments])

    assert exit_code == 1
    factory.assert_not_called()


def test_authentication_paths_cannot_be_explicit_introspection_targets():
    """An explicit authentication endpoint is rejected as an introspection target."""
    with pytest.raises(BrowserError):
        validate_settings(12, 5, ["https://example.test/token"])


@pytest.mark.parametrize(
    "kind,method,payload",
    [
        ("graphql", "POST", {"operationName": "Other", "query": "query Other { __typename }"}),
        ("graphql", "POST", {"query": "mutation Change { write }"}),
        ("definition", "POST", {}),
        ("definition", "GET", {"query": "private"}),
    ],
)
def test_schema_probe_adapter_rejects_other_methods_and_documents(kind: str, method: str, payload: dict[str, str]) -> None:
    """The private discovery adapter cannot send an application operation or a schema-document body.

    Args:
        kind: Type of schema probe the adapter is allowed to send.
        method: HTTP method the fixture asks the transport to send.
        payload: JSON body supplied to the request under test.
    """
    from website_client.self_discovery import _SchemaProbeTransport

    transport = _SchemaProbeTransport.for_probe(session(), kind, "https://example.test/schema", {})
    request = httpx.Request(method, "https://example.test/schema", json=payload)

    with pytest.raises(BrowserError):
        transport.handle_request(request)

    transport._session._connection.call.assert_not_called()


def test_schema_probe_adapter_rejects_changed_endpoints_and_preserves_one_request_scope() -> None:
    """A fixed probe validates its exact endpoint and retains the parent's one-request permission."""
    from graphql import get_introspection_query

    from website_client.self_discovery import _SchemaProbeTransport

    transport = _SchemaProbeTransport.for_probe(session(), "graphql", "https://example.test/graphql", {})
    payload = {"operationName": "IntrospectionQuery", "query": get_introspection_query()}
    changed = httpx.Request("POST", "https://example.test/other", json=payload)
    with pytest.raises(BrowserError):
        transport.handle_request(changed)
    request = httpx.Request("POST", "https://example.test/graphql", json=payload)

    assert transport._validate_request(request) == request.content
    assert transport._is_page_read(request, request.content) is False
    transport._next_request = None
    with pytest.raises(BrowserError, match="one request"):
        transport.handle_request(request)


def test_schema_probe_adapter_requires_its_repository_factory() -> None:
    """A transport not initialized as a selected schema probe rejects requests before browser activity."""
    from website_client.self_discovery import _SchemaProbeTransport

    transport = _SchemaProbeTransport.for_session(session(), "https://example.test/openapi.json", "GET")

    with pytest.raises(BrowserError, match="selected schema probe"):
        transport.handle_request(httpx.Request("GET", "https://example.test/openapi.json"))
