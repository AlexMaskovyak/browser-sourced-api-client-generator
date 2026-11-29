"""Validate the page evidence and terminal-free sign-in boundary for an automatic read."""

from types import SimpleNamespace

import httpx
import pytest

from website_client import browser
from website_client.browser import BrowserError, BrowserSession
from website_client.operation_requests import captured_browser_pages
from website_client.session_handoff import FreshViewRequests


@pytest.mark.parametrize(
    "page",
    [
        "https://other.example/records",
        "https://app.example/records?token=private",
        "https://app.example/employee/1234",
        "https://app.example/records#private",
        "https://app.example/records%2Fother",
        "http://app.example/records",
        None,
    ],
)
def test_automatic_login_rejects_unsafe_or_unscoped_page_evidence(page):
    """The generator does not enable automatic navigation to private or unrelated addresses."""
    report = {"source": "browser", "loginLanding": "https://app.example/dashboard"}
    assert captured_browser_pages(report, {"applicationPages": [page]}) is None


def test_automatic_login_requires_an_unambiguous_browser_observation():
    """Only one browser-observed page on the login origin authorizes automatic navigation."""
    landing = "https://app.example/dashboard"
    view = "https://app.example/records"
    report = {"source": "browser", "loginLanding": landing}
    assert captured_browser_pages(report, {"applicationPages": [view]}) == (landing, view)
    assert captured_browser_pages(report, {"applicationPages": [view, "https://app.example/other"]}) is None
    assert captured_browser_pages({**report, "source": "har"}, {"applicationPages": [view]}) is None


def test_automatic_login_times_out_before_read_when_mfa_never_finishes(monkeypatch, capsys):
    """Stay on the MFA step until the finite timeout and print a safe failure without reading stdin."""
    timestamps = iter([0, 1, 301])
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(timestamps)))
    session = SimpleNamespace(
        current_url=lambda: "https://app.example/mfa",
        _connection=SimpleNamespace(pump=lambda **options: None),
    )
    with pytest.raises(BrowserError, match="No API read was sent"):
        BrowserSession.wait_for_landing(session, "https://app.example/dashboard")
    assert "The read will start automatically" in capsys.readouterr().err


def test_automatic_login_preserves_cancellation(monkeypatch):
    """A user cancellation stops the sign-in wait before the protected read is attempted."""

    def cancel():
        """Model a cancellation raised by the temporary browser's liveness check."""
        raise KeyboardInterrupt

    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: 0))
    with pytest.raises(KeyboardInterrupt):
        BrowserSession.wait_for_landing(SimpleNamespace(current_url=cancel), "https://app.example/dashboard")


def test_view_allows_shell_queries_and_one_exact_native_sample():
    """Permit same-endpoint setup reads while stopping writes, replay and redirects."""

    api = "https://api.example/graphql"
    view = "https://app.example/pay"
    document = "https://app.example/employee"
    target = '{"operationName":"ListRecords","query":"query ListRecords { records { id } }","variables":{}}'
    setup = '{"operationName":"Layout","query":"query Layout { title }","variables":{}}'
    mutation = '{"operationName":"Update","query":"mutation Update { update { id } }","variables":{}}'
    calls = []
    connection = SimpleNamespace(call=lambda method, params: calls.append((method, params["requestId"])))
    guard = FreshViewRequests(view, httpx.Request("POST", api, content=target), [document])

    for request_id, url, method, body, redirect, resource in (
        ("view", view, "GET", "", None, "Document"),
        ("known-document", document, "GET", "", "view", "Document"),
        ("foreign-document", "https://app.example/other", "GET", "", "known-document", "Document"),
        ("setup", api, "POST", setup, None, "XHR"),
        ("asset", "https://assets.example/script.js", "GET", "", "changed-cdn", "Script"),
        ("foreign-setup", "https://other.example/graphql", "POST", setup, None, "XHR"),
        ("mutation", api, "POST", mutation, None, "XHR"),
        ("target", api, "POST", target, None, "XHR"),
        ("repeat", api, "POST", target, None, "XHR"),
        ("redirected-target", api, "POST", target, "target", "XHR"),
        ("redirected-get", "https://other.example/redirect", "GET", "", "target", "XHR"),
    ):
        guard.paused(
            connection,
            {
                "requestId": request_id,
                "redirectedRequestId": redirect,
                "resourceType": resource,
                "request": {"method": method, "url": url, "postData": body},
            },
        )

    assert [request_id for method, request_id in calls if method == "Fetch.continueRequest"] == ["view", "known-document", "setup", "asset", "target"]


def test_view_allows_two_selected_queries_once_and_blocks_mixed_documents():
    """A single view may issue two exact reads, but no replay, rewrite or mixed query and mutation."""
    api = "https://api.example/graphql"
    view = "https://app.example/records"
    first = '{"query":"query First { records { id } }"}'
    second = '{"operationName":"Second","query":"query Second { records { id } }"}'
    mixed = '{"operationName":"Layout","query":"query Layout { title } mutation Update { update { id } }"}'
    queries = [httpx.Request("POST", api, content=first), httpx.Request("POST", api, content=second)]
    guard = FreshViewRequests(view, queries, [])
    calls = []
    connection = SimpleNamespace(call=lambda method, params: calls.append((method, params["requestId"])))

    for identifier, url, body in (
        ("first", api, first),
        ("first-replay", api, first),
        ("first-rewrite", api, first.replace("id", "title")),
        ("mixed", api + "?operationName=Update", mixed),
        ("second", api, second),
        ("second-replay", api, second),
    ):
        guard.paused(connection, {"requestId": identifier, "resourceType": "XHR", "request": {"method": "POST", "url": url, "postData": body}})

    assert [identifier for action, identifier in calls if action == "Fetch.continueRequest"] == ["first", "second"]
