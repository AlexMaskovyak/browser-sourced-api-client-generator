"""Automatic Next actions require list evidence and a one-request read-only policy."""

import json
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import Mock

import pytest

from website_client.login_pagination import PaginationGuard, collection_target, follow_next, next_control


def page_entry(path: str = "/messages", body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return sanitized capture evidence with a synthetic JSON response.

    Args:
        path: Request path relative to the fixture's HTTPS origin.
        body: JSON object to serialize. Omit to supply a list and redacted cursor.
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
    entries = [page_entry(body=body)]

    selected = collection_target(entries)

    assert selected is None


def test_two_collection_candidates_are_ambiguous() -> None:
    """Two observed pageable collections cannot establish which Next is safe to use."""
    entries = [page_entry(), page_entry("/records")]

    selected = collection_target(entries)

    assert selected is None


def test_sanitized_list_and_continuation_select_the_observed_collection() -> None:
    """A single query-free collection can authorize selection without reading its cursor."""
    entries = [page_entry()]

    selected = collection_target(entries)

    assert selected == "https://example.test/messages"


def request(url: str = "https://example.test/messages?cursor=private", **changes: object) -> SimpleNamespace:
    """Return the fields used to classify a synthetic outgoing browser request.

    Args:
        url: Destination of the request.
        **changes: Additional synthetic properties beyond the predefined request fields.
    """
    return SimpleNamespace(url=url, method="GET", resource_type="fetch", post_data=None, is_navigation_request=lambda: False, redirected_from=None, **changes)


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
    outgoing = request()
    outgoing.__dict__.update(changes)
    connection = Mock()
    guard = PaginationGuard("https://example.test/messages", ("example.test", 443))

    assert guard.permits(outgoing) is False
    event = {
        "requestId": "blocked",
        "request": {"url": outgoing.url, "method": outgoing.method, "postData": outgoing.post_data},
        "resourceType": outgoing.resource_type.title(),
    }
    if outgoing.redirected_from is None:
        guard.paused(connection, event)
        connection.call.assert_called_once_with("Fetch.failRequest", {"requestId": "blocked", "errorReason": "BlockedByClient"})
    assert guard.sent is False


def test_exact_collection_get_can_only_be_sent_once() -> None:
    """The first observed continuation read consumes the budget, preventing retry or redirect."""
    guard = PaginationGuard("https://example.test/messages", ("example.test", 443))

    initial_send = guard.permits(request())
    repeated_send = guard.permits(request())

    assert initial_send is True
    assert repeated_send is False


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
    first, second = control(), control("Next page")
    assert next_control(page_with(first, second)) is None
    first.is_enabled.return_value = False
    assert next_control(page_with(first)) is None
    assert next_control(page_with(control(form="checkout"))) is None
    form_child = control()
    form_child.locator.return_value.count.return_value = 1
    assert next_control(page_with(form_child)) is None
    assert next_control(page_with(control(type="submit"))) is None


def test_next_selector_accepts_a_unique_ordinary_button() -> None:
    """One enabled non-form Next control is returned as the actual click target."""
    selected = control()
    assert next_control(page_with(selected)) is selected


def test_misleading_next_cannot_send_a_write_and_prior_reads_survive(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Next handler's POST is aborted and capture retains the original observed page.

    Args:
        monkeypatch: Replaces the worker restriction installation with a successful result.
    """
    monkeypatch.setattr("website_client.login_pagination.block_new_workers", lambda session: True)
    selected = control()
    page = page_with(selected)
    page.workers = []
    context = Mock(service_workers=[], pages=[object()])
    capture = Mock()
    capture.discovery.entries = [page_entry()]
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
    assert capture.discovery.entries == [page_entry()]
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
    capture.discovery.entries = [page_entry()]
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
    context = Mock(service_workers=[], pages=[object()])
    connection = Mock(on_event=None)
    session = SimpleNamespace(_context=context, _page=page, _connection=connection, _origin=("example.test", 443), _block_service_workers=True)
    listener = LoginCapture(session)
    listener.capture = Mock()
    listener.capture.discovery.entries = [page_entry()]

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
