"""Automatic Next actions require list evidence and a one-request read-only policy."""

import json
from collections.abc import Callable
from copy import deepcopy
from types import SimpleNamespace
from typing import Literal, Never, TypedDict
from unittest.mock import Mock

import pytest
from playwright.sync_api import Request

from website_client.login_pagination import MAX_CONTROLS, CollectionHAREntry, PaginationGuard, _PausedEvent, collection_target, follow_next, next_control


def collection_har_entry(path: str = "/messages", body: dict[str, object] | None = None) -> CollectionHAREntry:
    """Build a HAR entry in the shape the recorder passes to pagination.

    Args:
        path: Request path relative to the fixture's HTTPS origin.
        body: JSON object to serialize. Omit to supply a list and redacted cursor.

    Returns:
        A HAR entry whose request has a URL and GET method. Its response has
        HTTP status 200, the application/json media type and serialized JSON text.
    """
    response_body = {"items": [], "next_cursor": "[REDACTED]"} if body is None else body
    return {
        "request": {"url": "https://example.test" + path, "method": "GET"},
        "response": {"status": 200, "content": {"mimeType": "application/json", "text": json.dumps(response_body)}},
    }


@pytest.mark.parametrize(
    "body",
    [{"items": [], "next_cursor": None}, {"items": [], "next_cursor": 1}, {"next_cursor": "[REDACTED]"}, {"items": []}, {}],
    ids=["null-cursor", "numeric-cursor", "cursor-without-list", "list-without-cursor", "empty-object"],
)
def test_missing_list_or_string_continuation_yields_no_collection(body: dict[str, object]) -> None:
    """The selector returns no URL for an ordinary response or terminal page.

    Args:
        body: Synthetic JSON response missing a list, a string continuation, or both.
    """
    entries = [collection_har_entry(body=body)]

    selected = collection_target(entries)

    assert selected is None, "Pagination must skip a response without a list and a string cursor."


def test_two_collection_candidates_are_ambiguous() -> None:
    """Two observed pageable collections cannot establish which Next is safe to use."""
    entries = [collection_har_entry(), collection_har_entry("/records")]

    selected = collection_target(entries)

    assert selected is None, "Pagination must skip two competing collection URLs."


def test_sanitized_list_and_continuation_select_the_observed_collection() -> None:
    """A single query-free collection can authorize selection without reading its cursor."""
    entries = [collection_har_entry()]

    selected = collection_target(entries)

    assert selected == "https://example.test/messages", "Pagination must select the sole matching collection URL."


def continuation_request() -> Mock:
    """Return a Playwright request double for an eligible continuation GET.

    The request has exactly one synthetic cursor, resource type fetch, no
    body, no redirect source and a false navigation flag.
    """
    request = Mock(
        spec=Request,
        url="https://example.test/messages?cursor=private",
        method="GET",
        resource_type="fetch",
        post_data=None,
        redirected_from=None,
    )
    request.is_navigation_request.return_value = False
    return request


class _RequestOverrides(TypedDict, total=False):
    """Fields a rejected request can override on the eligible request double."""

    method: str
    post_data: str
    url: str
    resource_type: str
    is_navigation_request: Callable[[], bool]


@pytest.mark.parametrize(
    "changes",
    [
        {"method": "POST", "post_data": "{}"},
        {"url": "https://example.test/delete?cursor=private"},
        {"url": "https://foreign.test/messages?cursor=private"},
        {"url": "https://example.test/messages?action=delete"},
        {"url": "https://example.test/messages?cursor=one&cursor=two"},
        {"url": "https://example.test/messages?cursor=private&other=one"},
        {"url": "https://example.test/messages?cursor="},
        {"resource_type": "document", "is_navigation_request": lambda: True},
    ],
    ids=["post", "different-path", "foreign-origin", "action", "duplicate-cursor", "extra-argument", "empty-cursor", "navigation"],
)
def test_unexpected_traffic_is_rejected_before_send(changes: _RequestOverrides) -> None:
    """Misleading Next traffic cannot write, navigate or reach another collection.

    Args:
        changes: Request fields that make an otherwise eligible continuation ineligible.
    """
    outgoing = continuation_request()
    outgoing.configure_mock(**changes)
    connection = Mock()
    guard = PaginationGuard("https://example.test/messages", ("example.test", 443))

    event: _PausedEvent = {
        "requestId": "blocked",
        "request": {"url": outgoing.url, "method": outgoing.method, "postData": outgoing.post_data},
        "resourceType": outgoing.resource_type.title(),
    }
    continuation_allowed = guard.permits(outgoing)
    guard.paused(connection, event)

    assert continuation_allowed is False
    assert guard.sent is False
    connection.call.assert_called_once_with("Fetch.failRequest", {"requestId": "blocked", "errorReason": "BlockedByClient"})


def test_playwright_redirect_is_rejected_without_using_the_allowance() -> None:
    """Playwright redirect information makes an otherwise eligible GET ineligible."""
    outgoing = continuation_request()
    outgoing.redirected_from = continuation_request()
    guard = PaginationGuard("https://example.test/messages", ("example.test", 443))

    continuation_allowed = guard.permits(outgoing)

    assert continuation_allowed is False
    assert guard.sent is False


def test_exact_collection_get_can_only_be_sent_once() -> None:
    """The first eligible continuation consumes the budget and the repeat is rejected."""
    guard = PaginationGuard("https://example.test/messages", ("example.test", 443))

    first_request_allowed = guard.permits(continuation_request())
    repeat_request_allowed = guard.permits(continuation_request())

    assert first_request_allowed is True
    assert repeat_request_allowed is False


def control(text: str = "Next", **attributes: str | None) -> Mock:
    """Create one visible ordinary control with no form association by default.

    Args:
        text: Text returned by the synthetic control.
        **attributes: HTML attribute values keyed by name.
    """
    item = Mock()
    item.is_visible.return_value = True
    item.is_enabled.return_value = True
    item.get_attribute.side_effect = attributes.get
    item.inner_text.return_value = text
    item.locator.return_value.count.return_value = 0
    return item


def page_with(*controls: Mock) -> Mock:
    """Return a synthetic page exposing the provided controls.

    Args:
        *controls: Locator doubles in document order.
    """
    page = Mock()
    page.frames = [object()]
    page.locator.return_value.count.return_value = len(controls)
    page.locator.return_value.nth.side_effect = controls.__getitem__
    return page


def test_next_selector_rejects_ambiguous_disabled_and_form_controls() -> None:
    """Next must be unique, enabled and outside forms, regardless of its label."""
    ambiguous_page = page_with(control(), control("Next page"))
    disabled_button = control()
    disabled_button.is_enabled.return_value = False
    form_child = control()
    form_child.locator.return_value.count.return_value = 1
    linked_form_button = control(form="checkout")
    submit_button = control(type="submit")

    ambiguous_selection = next_control(ambiguous_page)
    disabled_selection = next_control(page_with(disabled_button))
    form_link_selection = next_control(page_with(linked_form_button))
    form_child_selection = next_control(page_with(form_child))
    submit_selection = next_control(page_with(submit_button))

    assert ambiguous_selection is None, "Two eligible buttons make the choice ambiguous."
    assert disabled_selection is None, "A disabled button cannot be clicked."
    assert form_link_selection is None, "An explicit form association excludes the button."
    assert form_child_selection is None, "A button nested in a form is excluded."
    assert submit_selection is None, "A submit button is excluded."


def test_next_selector_accepts_a_unique_ordinary_button() -> None:
    """One enabled non-form Next control is returned as the actual click target."""
    next_button = control()
    page = page_with(next_button)

    selected = next_control(page)

    assert selected is next_button


@pytest.mark.parametrize("over_limit", [False, True], ids=["at-limit", "above-limit"])
def test_next_selector_applies_initial_control_limit(over_limit: bool, *, control_limit: int = MAX_CONTROLS) -> None:
    """A unique Next is eligible at the control limit and excluded above it.

    Args:
        over_limit: Add one control beyond the existing page inventory limit.
        control_limit: Number of controls the selector may initially accept.
    """
    next_button = control()
    unrelated_button = control("Dashboard")
    other_control_count = control_limit - 1 + int(over_limit)
    page = page_with(next_button, *([unrelated_button] * other_control_count))
    expected_control = None if over_limit else next_button

    selected = next_control(page)

    assert control_limit == 200, "Pagination's initial control limit is 200."
    assert selected is expected_control


def test_misleading_next_cannot_send_a_write_and_prior_reads_survive(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Next handler's POST is aborted and capture retains the original observed page.

    Args:
        monkeypatch: Replaces the worker restriction installation with a successful result.
    """
    monkeypatch.setattr("website_client.login_pagination.block_new_workers", lambda session: True)
    selected = control()
    page = page_with(selected)
    page.workers = []
    context = Mock(service_workers=[], pages=[page])
    capture = Mock()
    capture.discovery.entries = [collection_har_entry()]
    original_entries = deepcopy(capture.discovery.entries)
    connection = Mock(on_event=None)
    session = SimpleNamespace(_context=context, _page=page, _connection=connection, _origin=("example.test", 443), _block_service_workers=True)

    write_event: _PausedEvent = {
        "requestId": "write",
        "request": {"url": "https://example.test/messages?cursor=private", "method": "POST", "postData": "{}"},
        "resourceType": "Fetch",
    }

    def click(*, timeout: float, no_wait_after: bool) -> Never:
        """Emulate a website click handler attempting a write under the installed guard.

        Args:
            timeout: Milliseconds allowed by the pagination call.
            no_wait_after: Whether Playwright should skip waiting for navigation.
        """
        connection.on_event("Fetch.requestPaused", write_event)
        raise RuntimeError("Blocked navigation")

    selected.click.side_effect = click

    follow_next(session, capture)

    connection.call.assert_any_call("Fetch.failRequest", {"requestId": "write", "errorReason": "BlockedByClient"})
    assert capture.discovery.entries == original_entries, "Blocking the write must preserve the previously captured reads."
    context.unroute.assert_not_called()


@pytest.mark.parametrize("channel_seen,workers,service_workers", [(True, [], []), (False, [object()], []), (False, [], [object()])])
def test_existing_worker_or_socket_channels_skip_the_action(channel_seen: bool, workers: list[object], service_workers: list[object]) -> None:
    """An existing worker or socket prevents an automatic control click.

    Args:
        channel_seen: Whether login observation saw an open socket or transport.
        workers: Synthetic page worker list.
        service_workers: Synthetic browser context service worker list.
    """
    selected = control()
    page = page_with(selected)
    page.workers = workers
    context = Mock(service_workers=service_workers, pages=[page])
    capture = Mock()
    capture.discovery.entries = [collection_har_entry()]
    connection = Mock(on_event=None)
    session = SimpleNamespace(_context=context, _page=page, _connection=connection, _origin=("example.test", 443))

    follow_next(session, capture, lambda: channel_seen)

    context.route.assert_not_called()
    selected.click.assert_not_called()


@pytest.mark.parametrize("event_stage", ["drain", "interception"])
def test_socket_observed_during_preparation_prevents_click(event_stage: Literal["drain", "interception"], monkeypatch: pytest.MonkeyPatch) -> None:
    """A socket event during preparation prevents the pending click.

    Args:
        event_stage: Preparation step that delivers the socket event.
        monkeypatch: Replaces the worker restriction installation with a successful result.
    """
    from website_client.login_capture import LoginCapture

    monkeypatch.setattr("website_client.login_pagination.block_new_workers", lambda session: True)
    selected = control()
    selected.click.side_effect = RuntimeError("Unexpected click")
    page = page_with(selected)
    page.workers = []
    context = Mock(service_workers=[], pages=[page])
    connection = Mock(on_event=None)
    session = SimpleNamespace(_context=context, _page=page, _connection=connection, _origin=("example.test", 443), _block_service_workers=True)
    listener = LoginCapture(session)
    listener.capture = Mock()
    listener.capture.discovery.entries = [collection_har_entry()]
    connection.on_event = listener.event

    def deliver_socket_during_interception(method: str, params: dict[str, object]) -> None:
        """Deliver a socket event after installing the paused-request listener.

        Args:
            method: Protocol command sent by the pagination code.
            params: Command fields accepted by the connection double.
        """
        if method == "Fetch.enable":
            connection.on_event("Network.webSocketCreated", {})

    if event_stage == "drain":
        listener.capture.drain.side_effect = lambda: listener.event("Network.webSocketCreated", {})
    else:
        connection.call.side_effect = deliver_socket_during_interception

    listener.follow_next()

    assert listener.channel_seen is True, "The listener must record that a socket appeared during setup."
    selected.click.assert_not_called()
