"""Automatic Next actions require list evidence and a one-request read-only policy."""

import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import Mock

import pytest

from website_client.login_pagination import PaginationGuard, collection_target, follow_next, next_control


def collection_exchange(path: str = "/messages", body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build one exchange in the shape the recorder passes to pagination.

    Args:
        path: Request path relative to the fixture's HTTPS origin.
        body: JSON object to serialize. Omit to supply a list and redacted cursor.

    Returns:
        An exchange containing the GET request and the successful response,
        with content type and serialized JSON in the response's content fields.
    """
    response_body = {"items": [], "next_cursor": "[REDACTED]"} if body is None else body
    return {
        "request": {"url": "https://example.test" + path, "method": "GET"},
        "response": {"status": 200, "content": {"mimeType": "application/json", "text": json.dumps(response_body)}},
    }


@pytest.mark.parametrize("body", [{"items": [], "next_cursor": None}, {"items": [], "next_cursor": 1}, {"next_cursor": "[REDACTED]"}, {"items": []}, {}])
def test_missing_list_or_string_continuation_never_authorizes_a_control(body: dict[str, Any]) -> None:
    """An ordinary response or terminal page does not authorize automatic pagination.

    Args:
        body: Synthetic JSON response missing a list, a string continuation, or both.
    """
    entries = [collection_exchange(body=body)]

    selected = collection_target(entries)

    assert selected is None


def test_two_collection_candidates_are_ambiguous() -> None:
    """Two observed pageable collections cannot establish which Next is safe to use."""
    entries = [collection_exchange(), collection_exchange("/records")]

    selected = collection_target(entries)

    assert selected is None


def test_sanitized_list_and_continuation_select_the_observed_collection() -> None:
    """A single query-free collection can authorize selection without reading its cursor."""
    entries = [collection_exchange()]

    selected = collection_target(entries)

    assert selected == "https://example.test/messages"


def continuation_request() -> SimpleNamespace:
    """Return an eligible browser request double with a synthetic cursor.

    The double exposes the request fields read by the guard, including the
    resource type and flags for navigation or a redirect.
    """
    return SimpleNamespace(
        url="https://example.test/messages?cursor=private",
        method="GET",
        resource_type="fetch",
        post_data=None,
        is_navigation_request=lambda: False,
        redirected_from=None,
    )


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
        {"redirected_from": object()},
    ],
)
def test_unexpected_traffic_is_rejected_before_send(changes: dict[str, object]) -> None:
    """Misleading Next traffic cannot write, navigate, redirect or reach another collection.

    Args:
        changes: Request fields that make an otherwise eligible continuation ineligible.
    """
    outgoing = continuation_request()
    outgoing.__dict__.update(changes)
    connection = Mock()
    guard = PaginationGuard("https://example.test/messages", ("example.test", 443))

    event = {
        "requestId": "blocked",
        "request": {"url": outgoing.url, "method": outgoing.method, "postData": outgoing.post_data},
        "resourceType": outgoing.resource_type.title(),
    }
    continuation_allowed = guard.permits(outgoing)
    # The paused event adapter does not expose Playwright's redirected_from field.
    if outgoing.redirected_from is None:
        guard.paused(connection, event)
        connection.call.assert_called_once_with("Fetch.failRequest", {"requestId": "blocked", "errorReason": "BlockedByClient"})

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

    assert next_control(ambiguous_page) is None, "Two eligible buttons make the choice ambiguous."
    assert next_control(page_with(disabled_button)) is None, "A disabled button cannot be clicked."
    assert next_control(page_with(control(form="checkout"))) is None, "An explicit form association excludes the button."
    assert next_control(page_with(form_child)) is None, "A button nested in a form is excluded."
    assert next_control(page_with(control(type="submit"))) is None, "A submit button is excluded."


def test_next_selector_accepts_a_unique_ordinary_button() -> None:
    """One enabled non-form Next control is returned as the actual click target."""
    next_button = control()
    page = page_with(next_button)

    selected = next_control(page)

    assert selected is next_button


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
    capture.discovery.entries = [collection_exchange()]
    original_entries = deepcopy(capture.discovery.entries)
    connection = Mock(on_event=None)
    session = SimpleNamespace(_context=context, _page=page, _connection=connection, _origin=("example.test", 443), _block_service_workers=True)

    def click(**kwargs: object) -> None:
        """Emulate a website click handler attempting a write under the installed guard.

        Args:
            **kwargs: Playwright click settings accepted by the double.
        """
        connection.on_event(
            "Fetch.requestPaused",
            {
                "requestId": "write",
                "request": {"url": "https://example.test/messages?cursor=private", "method": "POST", "postData": "{}"},
                "resourceType": "Fetch",
            },
        )
        raise RuntimeError("Blocked navigation")

    selected.click.side_effect = click

    follow_next(session, capture)

    connection.call.assert_any_call("Fetch.failRequest", {"requestId": "write", "errorReason": "BlockedByClient"})
    assert capture.discovery.entries == original_entries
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
    capture.discovery.entries = [collection_exchange()]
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
    listener.capture.discovery.entries = [collection_exchange()]

    def deliver_socket(*args: object) -> None:
        """Deliver the queued browser event at the selected preparation step.

        Args:
            *args: Protocol command and inputs when called by the connection.
        """
        if event_stage == "drain" or args[0] == "Fetch.enable":
            listener.event("Network.webSocketCreated", {})

    if event_stage == "drain":
        listener.capture.drain.side_effect = deliver_socket
    else:
        connection.call.side_effect = deliver_socket

    listener.follow_next()

    assert listener.channel_seen is True
    selected.click.assert_not_called()
