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


def test_observer_keeps_headers_scoped_and_discovers_only_after_login():
    """Discovery accepts only active same-site events, strips private URL data, and clears headers."""
    observer = DiscoveryObserver("https://example.test/app")
    event = {
        "documentURL": "https://example.test/app",
        "request": {
            "url": "https://api.example.test/graphql?query=query%20Probe%20%7B__typename%7D&private=do-not-store",
            "method": "GET",
            "headers": {"Authorization": "private-token", "Cookie": "private-cookie"},
        },
    }
    observer.event("Network.requestWillBeSent", event)

    assert observer.graphql_endpoints == []

    observer.discovering = True
    observer.event("Network.requestWillBeSent", {**event, "documentURL": "https://sso.test"})

    assert observer.graphql_endpoints == []

    observer.event("Network.requestWillBeSent", event)

    assert observer.graphql_endpoints == ["https://api.example.test/graphql"]
    assert observer.headers == {("api.example.test", 443): {"authorization": "private-token"}}
    assert "do-not-store" not in repr(vars(observer))

    observer.clear()

    assert observer.headers == {}


def test_headerless_origins_do_not_hide_a_late_graphql_endpoint() -> None:
    """A GraphQL request after headerless assets supplies the only stored origin."""
    observer = DiscoveryObserver("https://example.test/app")
    observer.discovering = True
    endpoint = "https://api.example.test/graphql"
    expected_headers = {("api.example.test", 443): {"authorization": "fixture-token"}}
    for number in range(MAX_AUTH_ORIGINS + 2):
        send_observer_request(observer, f"https://asset{number}.test/script.js")

    send_observer_request(observer, endpoint, headers={"Authorization": "fixture-token"}, graphql=True)

    assert observer.graphql_endpoints == [endpoint]
    assert observer.headers == expected_headers


def test_full_header_store_does_not_hide_a_late_graphql_endpoint() -> None:
    """A GraphQL request with an unstorable header still supplies a query-free endpoint."""
    observer = DiscoveryObserver("https://example.test/app")
    observer.discovering = True
    endpoint = "https://late.example.test/graphql"
    expected_headers = {(f"api{number}.test", 443): {"authorization": f"fixture-token-{number}"} for number in range(MAX_AUTH_ORIGINS)}
    for (host, _port), headers in expected_headers.items():
        send_observer_request(observer, f"https://{host}/data", headers=headers)

    send_observer_request(observer, f"{endpoint}?private=omit", headers={"Authorization": "unstored-token"}, graphql=True)

    assert observer.graphql_endpoints == [endpoint]
    assert observer.headers == expected_headers


def send_observer_request(observer: DiscoveryObserver, url: str, *, headers: dict[str, str] | None = None, graphql: bool = False) -> None:
    """Deliver a synthetic browser request event from the fixture website.

    Args:
        observer: Observer that receives the request event.
        url: Destination of the observed request.
        headers: Optional request headers. Omit to simulate a headerless request.
        graphql: Send a GraphQL query in a POST body when true. Otherwise send a GET.
    """
    request = {"url": url, "method": "POST" if graphql else "GET", "headers": headers or {}}
    if graphql:
        request["postData"] = json.dumps({"query": "query Probe { __typename }"})
    observer.event("Network.requestWillBeSent", {"documentURL": "https://example.test/app", "request": request})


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
