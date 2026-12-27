"""Follow at most one evidenced Next control under a collection-only traffic policy."""

import json
import re
import time
from collections.abc import Callable, Iterable
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NotRequired, TypedDict, cast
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


class _CollectionRequest(TypedDict):
    """Request method and sanitized address used to identify the collection."""

    method: str
    url: str


class _CollectionContent(TypedDict):
    """Response media type and optional sanitized JSON text."""

    mimeType: str
    text: NotRequired[str]


class _CollectionResponse(TypedDict):
    """HTTP status and content fields read from an exchange."""

    status: int
    content: _CollectionContent


class CollectionExchange(TypedDict):
    """Fields pagination reads from an exchange retained by the recorder."""

    request: _CollectionRequest
    response: _CollectionResponse


class _PausedRequest(TypedDict):
    """Request fields supplied by Chrome before sending."""

    url: str
    method: str
    postData: NotRequired[str | None]


class _PausedEvent(TypedDict):
    """Chrome request ID, request fields and optional resource type."""

    requestId: str
    request: _PausedRequest
    resourceType: NotRequired[str]


def follow_next(session: BrowserSession, capture: NetworkCapture, channel_seen: Callable[[], bool] | None = None) -> None:
    """Try one continuation after sign-in and leave any new reads on the recorder.

    Returns None after either a successful action or a skipped attempt. Earlier
    reads remain usable after an ordinary failure. A KeyboardInterrupt from
    browser cancellation propagates.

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
    observation_window_seconds: float = OBSERVE_SECONDS,
) -> None:
    """Select one eligible control, install browser request checks and observe the click.

    Args:
        session: Open temporary browser session with the confirmed dashboard.
        capture: Recorder to drain before selecting the control and after clicking.
        channel_seen: Optional callback indicating a socket or transport was observed.
        click_timeout_milliseconds: Time allowed for Playwright to click the control.
        observation_window_seconds: Time in which another browser check and drain can start after the click.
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
    # This deadline limits when another check and drain pass can start.
    deadline = time.monotonic() + observation_window_seconds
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
            guard.paused(connection, cast(_PausedEvent, params))
            return
        if previous is not None:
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
        if not in_main_frame:
            route.abort("blockedbyclient")
            return
        route.continue_()

    def block_socket(socket: WebSocketRoute) -> None:
        """Leave a routed socket disconnected by returning without opening its server connection.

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
    """Restrict new workers on the current login page before the optional click.

    Args:
        session: Open temporary browser session displaying the login dashboard.

    Returns:
        True when the page reports that it installed the restriction and found
        no existing service-worker controller or registration. False when the
        frame has a different origin or the browser script reports failure.
    """
    connection = session._connection
    frame = connection.call("Page.getFrameTree")["frameTree"]["frame"]
    if origin(frame["url"]) != session._origin:
        return False
    world = connection.call("Page.createIsolatedWorld", {"frameId": frame["id"], "worldName": "website-client-pagination-safety"})
    script = Path(__file__).with_name("pagination_workers.js").read_text(encoding="utf-8")
    result = connection.call("Runtime.evaluate", {"expression": script, "contextId": world["executionContextId"], "awaitPromise": True, "returnByValue": True})
    return not result.get("exceptionDetails") and result.get("result", {}).get("value") is True


def collection_target(entries: Iterable[CollectionExchange]) -> str | None:
    """Find the collection that a single optional Next click may read.

    Args:
        entries: Sanitized exchanges. Each request supplies its URL and HTTP method.
            Each response supplies its status, MIME type and optional body text.

    Returns:
        The sole observed URL from successful GETs without a query string whose
        JSON object contains both a top-level list and a recognized top-level
        continuation field with a string value. Return None if there are zero
        such URLs or more than one. Repeated observations of one URL count once.
    """
    # Deduplicate repeated reads of the same collection URL.
    eligible_urls = (_collection_url(entry["request"], entry["response"]) for entry in entries)
    targets = {url for url in eligible_urls if url is not None}
    has_one_target = len(targets) == 1
    return next(iter(targets)) if has_one_target else None


def _collection_url(request: _CollectionRequest, response: _CollectionResponse) -> str | None:
    """Return the URL of a successful query-free GET with a pageable JSON response.

    Args:
        request: Captured URL and HTTP method.
        response: Matching response status, media type, and optional body.

    Returns:
        The captured URL when the body supplies a collection list and a string
        continuation value. Return None if the request or response does not qualify.
    """
    # Reject requests that could be writes or continuation reads.
    content = response["content"]
    request_url = request["url"]
    parsed_url = urlsplit(request_url)
    is_initial_read = request["method"] == "GET" and not parsed_url.query
    if not is_initial_read:
        return None
    if not HTTPStatus.OK <= response["status"] < HTTPStatus.MULTIPLE_CHOICES:
        return None

    # A pageable response must be a JSON object containing continuation data.
    media_type = content["mimeType"]
    is_json_media_type = media_type == "application/json" or media_type.endswith("+json")
    if not is_json_media_type:
        return None
    try:
        body = json.loads(content.get("text", ""))
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    has_collection_shape = _has_collection_shape(body)
    return request_url if has_collection_shape else None


def _has_collection_shape(body: dict[str, object], *, continuation_field_pattern: re.Pattern[str] = CONTINUATION) -> bool:
    """Check the top-level fields of an observed JSON object for collection evidence.

    Args:
        body: Decoded JSON object from the response.
        continuation_field_pattern: Recognized names of continuation fields.

    Returns:
        True when the object has a list field and a recognized string continuation
        field. False if either is absent. An empty list or string still qualifies.
    """
    has_list = any(isinstance(value, list) for value in body.values())
    has_continuation = any(continuation_field_pattern.fullmatch(name) and isinstance(value, str) for name, value in body.items())
    return has_list and has_continuation


def next_control(page: Page) -> Locator | None:
    """Find the control that the caller can click under the request restrictions.

    Args:
        page: Confirmed Playwright page with the observed collection.

    Returns:
        The sole visible, enabled control whose aria-label, or visible text when
        that attribute is empty or absent, matches Next. Controls inside or
        associated with a form and submit or reset controls are excluded. Return
        None if no control qualifies, several qualify or the initial inventory
        exceeds the control limit.
    """
    eligible = _eligible_next_controls(page)
    return eligible[0] if len(eligible) == 1 else None


def _eligible_next_controls(
    page: Page,
    *,
    control_limit: int = MAX_CONTROLS,
    text_timeout_milliseconds: int = ACTION_TIMEOUT_MILLISECONDS,
    next_label_pattern: re.Pattern[str] = NEXT,
) -> list[Locator]:
    """Find eligible Next controls in document order.

    Args:
        page: Playwright page to inspect for controls.
        control_limit: Maximum initial count of buttons and links to inspect.
        text_timeout_milliseconds: Time allowed to read a candidate's visible text.
        next_label_pattern: Pattern matched against the stripped label or text.

    Returns:
        Visible, enabled Next locators without a form association. An empty
        list means none qualified or the initial count was above the limit.
    """
    controls = page.locator('button, [role="button"], a[href]')
    if controls.count() > control_limit:
        return []
    eligible: list[Locator] = []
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
    return eligible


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

    def permits(self, request: Request | SimpleNamespace) -> bool:
        """Return whether a request is the single allowed continuation.

        Args:
            request: Playwright request or a Chrome request with its URL, method,
                resource type, body and navigation flag. The Chrome event adapter
                leaves the redirect source unset.

        Returns:
            True for the first eligible same-origin GET to the observed collection
            with one recognized, non-empty cursor argument. This consumes the
            allowance for the lifetime of this guard. False for a rejected
            request, including page navigation, a redirect reported by Playwright
            or any send after the allowance was used. Rejection keeps the current
            allowance.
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
                and self._has_cursor_argument(arguments)
                and request.redirected_from is None
                and request_allowed(request, self.allowed_origin) is None
            )
        except (BrowserError, ValueError, TypeError):
            return False
        if not eligible:
            return False
        self.sent = True
        return True

    @staticmethod
    def _has_cursor_argument(arguments: list[tuple[str, str]], *, cursor_argument_pattern: re.Pattern[str] = CURSOR_ARGUMENT) -> bool:
        """Check the parsed query for exactly one recognized continuation argument.

        Args:
            arguments: Decoded query names and values in URL order.
            cursor_argument_pattern: Names accepted for the continuation argument.

        Returns:
            True for exactly one recognized name with a non-empty string value.
            False for empty, repeated or unrelated arguments.
        """
        if len(arguments) != 1:
            return False
        name, value = arguments[0]
        return bool(cursor_argument_pattern.fullmatch(name)) and bool(value)

    def paused(self, connection: Connection, event: _PausedEvent) -> None:
        """Tell Chrome to send or reject the paused request at its reported URL.

        The event adapter supplies no redirect source. The same read rules and
        the single-send allowance apply whenever Chrome pauses a request.

        Args:
            connection: Chrome protocol connection serving the selected page.
            event: Chrome event with its request ID, optional resource type,
                and request URL, method and optional body text.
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
        if not self.permits(request):
            connection.call("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "BlockedByClient"})
            return
        connection.call("Fetch.continueRequest", {"requestId": event["requestId"]})
