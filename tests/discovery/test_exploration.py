import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from website_client.browser import BrowserError
from website_client.cli import main
from website_client.contracts import MAX_MODULE_BYTES, FrontendContracts, _form_encoding, extract_documents
from website_client.discovery import Discovery
from website_client.exploration import SiteExplorer, validate_exploration
from website_client.exploration_policy import clean_navigation, graphql_read, request_allowed, safe_address


def request(
    method="GET",
    url="https://example.test/items",
    payload=None,
    navigation=False,
    resource_type="fetch",
):
    """Expose the Playwright request fields the exploration policy uses to classify traffic."""
    return SimpleNamespace(
        url=url,
        method=method,
        post_data=json.dumps(payload) if payload is not None else None,
        resource_type=resource_type,
        is_navigation_request=lambda: navigation,
    )


@pytest.mark.parametrize(
    "href",
    [
        "https://other.test/orders",
        "http://example.test/orders",
        "javascript:alert(1)",
        "/logout",
        "/items/delete",
        "/orders?action=cancel",
        "/orders?token=secret",
        "/statement.pdf",
        "#heading",
    ],
)
def test_navigation_excludes_actions_external_sites_and_downloads(href):
    """Navigation rejects actions, foreign or insecure addresses, downloads, and fragment-only links."""
    assert clean_navigation("https://example.test/app", href, ("example.test", 443)) is None


def test_spa_and_pagination_links_preserve_runtime_addresses():
    """Navigation preserves SPA and pagination addresses while reported addresses hide search values."""
    assert clean_navigation("https://example.test/app", "/#/orders?page=2", ("example.test", 443)) == "https://example.test/#/orders?page=2"
    assert clean_navigation("https://example.test/app", "?page=2", ("example.test", 443)) == "https://example.test/app?page=2"
    assert "customer@example" not in safe_address("https://example.test/orders?search=customer@example.test")


@pytest.mark.parametrize(
    "payload",
    [
        {"query": "mutation Save { save }"},
        {
            "operationName": "Save",
            "extensions": {"persistedQuery": {"sha256Hash": "hash"}},
        },
        [{"query": "query Read { items }"}, {"query": "mutation Save { save }"}],
        {"query": "query A { items } query B { items }"},
        {"query": "broken"},
    ],
)
def test_only_selected_graphql_queries_are_readable(payload):
    """Mutations, ambiguous selections, persisted operations, and malformed GraphQL are blocked."""
    assert graphql_read(payload) is False
    assert request_allowed(request("POST", payload=payload), ("example.test", 443)) is not None


def test_selected_query_may_share_document_with_an_unselected_mutation():
    """An explicitly selected query remains allowed when its document also declares a mutation."""
    payload = {
        "query": "query Read { items } mutation Save { save }",
        "operationName": "Read",
    }

    assert graphql_read(payload)
    assert request_allowed(request("POST", payload=payload), ("example.test", 443)) is None


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_unknown_writes_are_blocked(method):
    """Unrecognized state-changing HTTP methods receive a blocking reason."""
    assert request_allowed(request(method, payload={"amount": 12}), ("example.test", 443))


def test_get_graphql_mutation_and_off_site_redirect_are_blocked():
    """GET mutations and foreign navigation are blocked while a CDN script remains allowed."""
    assert request_allowed(
        request(url="https://example.test/graphql?query=mutation%20Save%20%7Bsave%7D"),
        ("example.test", 443),
    )
    assert (
        request_allowed(
            request(url="https://other.test/page", navigation=True),
            ("example.test", 443),
        )
        == "off_site_navigation"
    )
    assert (
        request_allowed(
            request(url="https://cdn.example.test/create-form.js", resource_type="script"),
            ("example.test", 443),
        )
        is None
    )


def test_source_literals_include_writes_without_executing_source(tmp_path):
    """Literal extraction finds declared operations without executing code and skips interpolation."""
    source = 'const value = {body: "mutation Add($name: String!) { add(name: $name) { id } }"}; throw Error("must not execute");'
    documents = extract_documents(source)

    assert len(documents) == 1
    assert "mutation Add" in documents[0]
    assert extract_documents('gql`query Dynamic { item(id: "${secret}") { id } }`') == []
    assert extract_documents("graphql`query Read { items { id } }`")


def test_frontend_declarations_are_separate_from_observed_endpoints():
    """Deferred script inspection exports an unexecuted mutation without inventing observed endpoints."""
    connection = Mock()
    connection.call.return_value = {"body": 'const source={body: "mutation Save($name: String!) { save(name: $name) { id } }"};'}
    discovery = Discovery()
    frontend = FrontendContracts(connection, discovery, ("example.test", 443))
    frontend.event(
        "Network.responseReceived",
        {
            "requestId": "1",
            "type": "Script",
            "response": {"url": "https://example.test/create-form.js"},
        },
    )
    frontend.event("Network.loadingFinished", {"requestId": "1"})

    connection.call.assert_not_called()

    frontend.drain()
    declared_operation = frontend.modules[0]["operations"][0]

    assert declared_operation["kind"] == "mutation"
    assert declared_operation["executed"] is False
    assert declared_operation["variables"] == {"name": "String!"}
    assert discovery.documents
    assert not discovery.endpoints
    assert "mutation Save" in discovery.files("browser")["operations.graphql"]


def test_raised_script_limit_preserves_declarations_and_masked_fetch_hints(*, default_module_bytes: int = MAX_MODULE_BYTES) -> None:
    """Apply the configured script budget equally to GraphQL declarations and unverified fetch calls.

    Args:
        default_module_bytes: Padding size in bytes, defaulting to the ordinary module limit.
    """
    # Include a declaration after enough padding to exceed the default module limit.
    script = " " * default_module_bytes + 'gql`query Orders { orders { id } }`; fetch("/api/orders")'
    script_size = len(script.encode())
    connection = Mock()
    connection.call.return_value = {"body": script}
    discovery = Discovery()
    frontend = FrontendContracts(connection, discovery, ("example.test", 443))
    url = "https://example.test/orders.js"
    frontend.event("Network.responseReceived", {"requestId": "orders", "type": "Script", "response": {"url": url}})
    frontend.event("Network.loadingFinished", {"requestId": "orders"})

    frontend.drain(max_module_bytes=script_size, max_source_bytes=script_size)

    # Neither source of static evidence is an observed operation.
    assert frontend.omitted == 0, "A script exactly at both configured limits must be accepted"
    assert discovery.documents, "Raising the module limit must also allow extraction of the query"
    patterns = {reference.pattern for reference in discovery.unresolved_urls}
    assert patterns == {"/api/{segment}"}, f"Expected a masked fetch hint, got {patterns}"
    assert not discovery.endpoints, "Source code alone cannot establish an observed endpoint"


def test_interception_records_write_shape_without_values():
    """A write is aborted and reported with its field types while private values are discarded."""
    browser = SimpleNamespace(current_url=lambda: "https://example.test/app", _origin=("example.test", 443))
    explorer = SiteExplorer(browser)
    intercepted = Mock()
    intercepted.request = request("POST", payload={"amount": 1234, "customer": "private-name"})
    explorer._guard(intercepted)

    intercepted.abort.assert_called_once()
    intercepted.continue_.assert_not_called()
    assert explorer.blocked[0]["requestSchema"]["properties"]["amount"]["type"] == "integer"

    blocked_requests_json = json.dumps(explorer.blocked)

    assert "private-name" not in blocked_requests_json
    assert "1234" not in blocked_requests_json


def test_exploration_refuses_a_session_with_active_service_workers():
    """Exploration preparation rejects a session that allows service workers."""
    browser = SimpleNamespace(current_url=lambda: "https://example.test/app", _block_service_workers=False)
    with pytest.raises(BrowserError, match="service workers"):
        SiteExplorer(browser).prepare()


def test_websocket_guard_never_connects_to_the_server_or_waits_for_close():
    """The WebSocket guard reports an unsent connection without connecting or awaiting closure."""
    browser = SimpleNamespace(current_url=lambda: "https://example.test/app")
    explorer = SiteExplorer(browser)
    socket = Mock()
    explorer._websocket(socket)

    socket.connect_to_server.assert_not_called()
    socket.close.assert_not_called()
    assert explorer.blocked[0]["sent"] is False


@pytest.mark.parametrize("status,expected_clicks", [(0, 1), (200, 3)])
def test_pagination_uses_request_progress_without_reading_page_contents(monkeypatch, status, expected_clicks):
    """Pagination stops on failed progress and continues on successful responses without reading page HTML."""
    page = Mock()
    page.url = "https://example.test/app"
    browser = SimpleNamespace(current_url=lambda: page.url, _page=page)
    explorer = SiteExplorer(browser, max_actions=3)
    explorer.deadline_seconds = time.monotonic() + 10
    capture = SimpleNamespace(discovery=SimpleNamespace(entries=[]))
    button = Mock()
    button.click.side_effect = lambda **_kwargs: capture.discovery.entries.append({"response": {"status": status}})
    monkeypatch.setattr(explorer, "_controls", lambda: iter([(button, "Next", "pagination", 0)]))
    monkeypatch.setattr(explorer, "_inspect", Mock())
    monkeypatch.setattr(explorer, "_settle", Mock())
    explorer._walk_controls(capture, Mock(), 0)

    assert button.click.call_count == expected_clicks
    page.content.assert_not_called()


@pytest.mark.parametrize(
    "invalid_setting",
    [
        pytest.param({"max_pages": 0}, id="zero-pages"),
        pytest.param({"max_actions": 0}, id="zero-actions"),
        pytest.param({"max_depth": -1}, id="negative-depth"),
        pytest.param({"duration_seconds": 0}, id="zero-duration"),
    ],
)
def test_exploration_budgets_are_validated(invalid_setting):
    """Nonpositive exploration limits and negative depth raise BrowserError."""
    settings = {"max_pages": 20, "max_actions": 60, "max_depth": 3, "duration_seconds": 120}
    settings.update(invalid_setting)

    with pytest.raises(BrowserError):
        validate_exploration(**settings)


@pytest.mark.parametrize(
    "arguments",
    [
        ["--har", "file.har", "--explore"],
        ["--url", "https://example.test", "--max-pages", "3"],
        ["--url", "https://example.test", "--explore", "--max-pages", "0"],
        ["--url", "https://example.test", "--explore", "--observe-seconds", "3"],
    ],
)
def test_exploration_cli_validation_precedes_login(monkeypatch, tmp_path, arguments):
    """Invalid exploration arguments fail before the browser factory is called."""
    factory = Mock(side_effect=AssertionError("Must validate first"))
    monkeypatch.setattr("website_client.cli.BrowserSession", factory)
    exit_code = main(["discover", "--output", str(tmp_path / "new"), *arguments])

    assert exit_code == 1
    factory.assert_not_called()


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        (None, "multipart/form-data"),
        ("TEXT/PLAIN", "text/plain"),
        ("MuLtIpArT/FoRm-DaTa", "multipart/form-data"),
        ("application/x-www-form-urlencoded", "application/x-www-form-urlencoded"),
        ("", "application/x-www-form-urlencoded"),
        (" text/plain ", "application/x-www-form-urlencoded"),
    ],
)
def test_only_missing_submitter_encoding_inherits_multipart(declared: str | None, expected: str) -> None:
    """A missing override inherits multipart while empty or invalid keywords use the HTML default.

    Args:
        declared: Submitter encoding attribute, or None when omitted.
        expected: Encoding the report should record for this submitter.
    """
    observed = _form_encoding(declared, inherited="multipart/form-data")

    assert observed == expected, f"Unexpected encoding for formenctype={declared!r}"
