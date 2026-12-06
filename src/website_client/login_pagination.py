"""Follow at most one evidenced Next control under a collection-only traffic policy."""

import json
import re
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import BrowserContext, Locator, Page, Request, Route, WebSocketRoute

from .browser import BrowserError, BrowserSession, Connection, origin
from .capture import NetworkCapture
from .exploration_policy import request_allowed

MAX_CONTROLS = 200
ACTION_TIMEOUT_MILLISECONDS = 3000
OBSERVE_SECONDS = 1
NEXT = re.compile(r"next(?:\s+(?:page|results|items))?", re.I)
CONTINUATION = re.compile(r"(?:next[_-]?(?:cursor|token)|continuation[_-]?(?:cursor|token))", re.I)
CURSOR_ARGUMENT = re.compile(r"(?:(?:next[_-]?|continuation[_-]?)?(?:cursor|token)|page[_-]?token)", re.I)


def follow_next(session: BrowserSession, capture: NetworkCapture, channel_seen: Callable[[], bool] | None = None) -> None:
    """Try one continuation after sign-in, keeping earlier reads if it cannot complete.

    Args:
        session: Open temporary browser session with the confirmed dashboard.
        capture: Recorder holding the reads observed so far.
        channel_seen: Optional check for a socket or transport already observed
            during login. Omit when no caller tracks those events.
    """
    try:
        _follow_next(session, capture, channel_seen)
    except Exception:
        # Eligibility is optional. Existing observations remain usable if a site's
        # control disappears or a safety check blocks its handler's traffic.
        pass


def _follow_next(
    session: BrowserSession,
    capture: NetworkCapture,
    channel_seen: Callable[[], bool] | None,
    *,
    click_timeout_milliseconds: int = ACTION_TIMEOUT_MILLISECONDS,
    observe_seconds: float = OBSERVE_SECONDS,
) -> None:
    """Select one eligible control, install browser request checks and observe the click.

    Args:
        session: Open temporary browser session with the confirmed dashboard.
        capture: Recorder to drain before selecting the control and after clicking.
        channel_seen: Optional callback indicating a socket or transport was observed.
        click_timeout_milliseconds: Time allowed for the browser click in milliseconds.
        observe_seconds: Window in which to start another drain pass after the click.
    """
    capture.drain()
    context, page = session._context, session._page
    target = collection_target(capture.discovery.entries)
    if not target or (channel_seen is not None and channel_seen()) or page.workers or context.service_workers:
        return
    if len(context.pages) != 1 or len(page.frames) != 1:
        return
    control = next_control(page)
    if control is None:
        return

    _guard_browser_requests(session, context, page, target)
    if not block_new_workers(session):
        return
    capture.drain()
    if (channel_seen is not None and channel_seen()) or page.workers or context.service_workers:
        return
    if len(context.pages) != 1 or len(page.frames) != 1:
        return

    control.click(timeout=click_timeout_milliseconds, no_wait_after=True)
    deadline = time.monotonic() + observe_seconds
    while time.monotonic() < deadline:
        session._check()
        capture.drain()
    # Keep all guards until this temporary login context closes. Delayed page
    # callbacks must not acquire unrestricted traffic after observation ends.


def _guard_browser_requests(session: BrowserSession, context: BrowserContext, page: Page, target: str) -> None:
    """Install the request checks on the current session through context closure.

    Args:
        session: Open temporary browser session whose page will click the control.
        context: Context in which to restrict requests and close popups.
        page: Selected page whose main-frame requests can reach the request checks.
        target: Observed query-free collection URL eligible for one continuation.
    """
    guard = PaginationGuard(target, session._origin)
    connection = session._connection
    previous = connection.on_event

    def event(method: str, params: dict[str, Any]) -> None:
        """Decide paused sends and forward other events to the previous listener.

        Args:
            method: Chrome DevTools Protocol event name.
            params: Fields for the supplied event.
        """
        if method == "Fetch.requestPaused":
            guard.paused(connection, params)
        elif previous is not None:
            previous(method, params)

    def http_guard(route: Route) -> None:
        """Pass main-frame requests to the protocol checks and block other frames.

        Args:
            route: Playwright route holding a request before it is sent.
        """
        try:
            in_main_frame = route.request.frame == page.main_frame
        except Exception:
            in_main_frame = False
        if in_main_frame:
            route.continue_()
        else:
            route.abort("blockedbyclient")

    def block_socket(socket: WebSocketRoute) -> None:
        """Keep a routed socket disconnected.

        Args:
            socket: Playwright route for the new socket.
        """

    def close_popup(popup: Page) -> None:
        """Close a popup while the context policy blocks its initial request.

        Args:
            popup: Page that opened while the restrictions were active.
        """
        popup.close()

    context.route("**/*", http_guard)
    context.route_web_socket("**/*", block_socket)
    context.on("page", close_popup)
    connection.on_event = event
    connection.call("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})


def block_new_workers(session: BrowserSession) -> bool:
    """Return whether the worker-start restriction was installed on the current page.

    Args:
        session: Open temporary browser session with an eligible dashboard.
    """
    connection = session._connection
    frame = connection.call("Page.getFrameTree")["frameTree"]["frame"]
    if origin(frame["url"]) != session._origin:
        return False
    world = connection.call("Page.createIsolatedWorld", {"frameId": frame["id"], "worldName": "website-client-pagination-safety"})
    script = Path(__file__).with_name("pagination_workers.js").read_text(encoding="utf-8")
    result = connection.call("Runtime.evaluate", {"expression": script, "contextId": world["executionContextId"], "awaitPromise": True, "returnByValue": True})
    return not result.get("exceptionDetails") and result.get("result", {}).get("value") is True


def collection_target(entries: Iterable[dict[str, Any]], *, continuation_field_pattern: re.Pattern[str] = CONTINUATION) -> str | None:
    """Return the sole observed query-free collection URL, or None when ambiguous or absent.

    Args:
        entries: Sanitized exchanges including each request and response content.
        continuation_field_pattern: Accepted JSON field names for a string continuation.
    """
    targets = set()
    for entry in entries:
        request, response = entry["request"], entry["response"]
        content = response["content"]
        parsed = urlsplit(request["url"])
        if request["method"] != "GET" or parsed.query or not 200 <= response["status"] < 300:
            continue
        if not (content["mimeType"] == "application/json" or content["mimeType"].endswith("+json")):
            continue
        try:
            body = json.loads(content.get("text", ""))
        except ValueError:
            continue
        if not isinstance(body, dict):
            continue
        has_list = any(isinstance(value, list) for value in body.values())
        has_continuation = any(continuation_field_pattern.fullmatch(name) and isinstance(value, str) for name, value in body.items())
        if has_list and has_continuation:
            targets.add(request["url"])
    return next(iter(targets)) if len(targets) == 1 else None


def next_control(
    page: Page,
    *,
    max_controls: int = MAX_CONTROLS,
    text_timeout_milliseconds: int = ACTION_TIMEOUT_MILLISECONDS,
    next_label_pattern: re.Pattern[str] = NEXT,
) -> Locator | None:
    """Return the sole visible enabled Next control outside forms, or None.

    Args:
        page: Confirmed Playwright page with the observed collection.
        max_controls: Reject the selection if the initial inventory exceeds this count.
        text_timeout_milliseconds: Time allowed to read a candidate's text in milliseconds.
        next_label_pattern: Pattern matched against the control's aria-label or visible text.
    """
    controls = page.locator('button, [role="button"], a[href]')
    if controls.count() > max_controls:
        return None
    eligible = []
    for index in range(controls.count()):
        control = controls.nth(index)
        if not control.is_visible() or not control.is_enabled() or control.get_attribute("aria-disabled") == "true":
            continue
        if control.get_attribute("type") in {"submit", "reset"} or control.get_attribute("form") is not None:
            continue
        if control.locator('xpath=ancestor::*[self::form or @role="form"]').count():
            continue
        text = control.get_attribute("aria-label") or control.inner_text(timeout=text_timeout_milliseconds)
        if next_label_pattern.fullmatch(text.strip()):
            eligible.append(control)
    return eligible[0] if len(eligible) == 1 else None


class PaginationGuard:
    """Admit one website-authored continuation GET and block every other request."""

    def __init__(self, target: str, allowed_origin: tuple[str, int]) -> None:
        """Store the observed collection and an unused one-request budget.

        Args:
            target: Query-free URL of the collection seen during capture.
            allowed_origin: HTTPS hostname and effective port of the login website.
        """
        self.target = urlsplit(target)
        self.allowed_origin = allowed_origin
        self.sent = False

    def permits(self, request: Request | SimpleNamespace, *, cursor_argument_pattern: re.Pattern[str] = CURSOR_ARGUMENT) -> bool:
        """Return whether a request is the single allowed continuation.

        Args:
            request: Playwright request or equivalent fields from a paused Chrome send.
            cursor_argument_pattern: Accepted query names for the continuation value.

        Returns:
            True for the first eligible same-origin GET to the observed collection.
            Returning True consumes the one-request budget.
        """
        try:
            parsed = urlsplit(request.url)
            arguments = parse_qsl(parsed.query, keep_blank_values=True)
            eligible = (
                not self.sent
                and request.method == "GET"
                and request.resource_type in {"fetch", "xhr"}
                and not request.is_navigation_request()
                and not request.post_data
                and origin(request.url) == self.allowed_origin
                and parsed.path == self.target.path
                and len(arguments) == 1
                and bool(cursor_argument_pattern.fullmatch(arguments[0][0]))
                and bool(arguments[0][1])
                and request.redirected_from is None
                and request_allowed(request, self.allowed_origin) is None
            )
        except (BrowserError, ValueError, TypeError):
            eligible = False
        if eligible:
            self.sent = True
        return eligible

    def paused(self, connection: Connection, event: dict[str, Any]) -> None:
        """Tell Chrome to send or reject the paused request.

        Args:
            connection: Chrome protocol connection serving the selected page.
            event: Paused request event with its ID, resource type and request fields.
        """
        raw = event["request"]
        request = SimpleNamespace(
            url=raw["url"],
            method=raw["method"],
            post_data=raw.get("postData"),
            resource_type=event.get("resourceType", "").lower(),
            is_navigation_request=lambda: event.get("resourceType") == "Document",
            redirected_from=None,
        )
        if self.permits(request):
            connection.call("Fetch.continueRequest", {"requestId": event["requestId"]})
        else:
            connection.call("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "BlockedByClient"})
