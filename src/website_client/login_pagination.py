"""Follow at most one evidenced Next control under a collection-only traffic policy."""

import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

from .browser import BrowserError, origin
from .exploration_policy import request_allowed

MAX_CONTROLS = 200
ACTION_TIMEOUT_MILLISECONDS = 3000
OBSERVE_SECONDS = 1
NEXT = re.compile(r"next(?:\s+(?:page|results|items))?", re.I)
CONTINUATION = re.compile(r"(?:next[_-]?(?:cursor|token)|continuation[_-]?(?:cursor|token))", re.I)
CURSOR_ARGUMENT = re.compile(r"(?:(?:next[_-]?|continuation[_-]?)?(?:cursor|token)|page[_-]?token)", re.I)


def follow_next(session, capture, channel_seen=None):
    """Try one evidenced Next; lookup, timeout or blocked navigation retains prior reads."""
    try:
        _follow_next(session, capture, channel_seen)
    except Exception:
        # Eligibility is optional. Existing observations remain usable if a site's
        # control disappears or a safety check blocks its handler's traffic.
        pass


def _follow_next(session, capture, channel_seen):
    """Inspect and click under guards that remain installed until context closure."""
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
    guard = PaginationGuard(target, session._origin)
    connection = session._connection
    previous = connection.on_event

    def event(method, params):
        """Apply the pre-send decision before forwarding passive capture events."""
        if method == "Fetch.requestPaused":
            guard.paused(connection, params)
        elif previous is not None:
            previous(method, params)

    def http_guard(route):
        """Let CDP inspect this page; block worker, popup and other-page requests."""
        try:
            in_main_frame = route.request.frame == page.main_frame
        except Exception:
            in_main_frame = False
        if in_main_frame:
            route.continue_()
        else:
            route.abort("blockedbyclient")

    def block_socket(socket):
        """Leave a routed socket disconnected rather than opening its server connection."""

    def close_popup(popup):
        """Close a popup while the context policy blocks its initial request."""
        popup.close()

    context.route("**/*", http_guard)
    context.route_web_socket("**/*", block_socket)
    context.on("page", close_popup)
    connection.on_event = event
    connection.call("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
    if not block_new_workers(session):
        return
    capture.drain()
    if (channel_seen is not None and channel_seen()) or page.workers or context.service_workers:
        return
    if len(context.pages) != 1 or len(page.frames) != 1:
        return
    control.click(timeout=ACTION_TIMEOUT_MILLISECONDS, no_wait_after=True)
    deadline = time.monotonic() + OBSERVE_SECONDS
    while time.monotonic() < deadline:
        session._check()
        capture.drain()
    # Keep all guards until this temporary login context closes. Delayed page
    # callbacks must not acquire unrestricted traffic after observation ends.


def block_new_workers(session):
    """Apply worker-src only to an eligible, unregistered single-frame dashboard."""
    connection = session._connection
    frame = connection.call("Page.getFrameTree")["frameTree"]["frame"]
    if origin(frame["url"]) != session._origin:
        return False
    world = connection.call("Page.createIsolatedWorld", {"frameId": frame["id"], "worldName": "website-client-pagination-safety"})
    script = Path(__file__).with_name("pagination_workers.js").read_text(encoding="utf-8")
    result = connection.call("Runtime.evaluate", {"expression": script, "contextId": world["executionContextId"], "awaitPromise": True, "returnByValue": True})
    return not result.get("exceptionDetails") and result.get("result", {}).get("value") is True


def collection_target(entries):
    """Select one successful query-free JSON list with a string continuation field."""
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
        has_continuation = any(CONTINUATION.fullmatch(name) and isinstance(value, str) for name, value in body.items())
        if has_list and has_continuation:
            targets.add(request["url"])
    return next(iter(targets)) if len(targets) == 1 else None


def next_control(page):
    """Return one visible enabled Next outside forms, or nothing when ambiguous."""
    controls = page.locator('button, [role="button"], a[href]')
    if controls.count() > MAX_CONTROLS:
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
        text = control.get_attribute("aria-label") or control.inner_text(timeout=ACTION_TIMEOUT_MILLISECONDS)
        if NEXT.fullmatch(text.strip()):
            eligible.append(control)
    return eligible[0] if len(eligible) == 1 else None


class PaginationGuard:
    """Admit one website-authored continuation GET and block every other request."""

    def __init__(self, target, allowed_origin):
        """Keep only the observed collection address and a one-request budget."""
        self.target = urlsplit(target)
        self.allowed_origin = allowed_origin
        self.sent = False

    def permits(self, request):
        """Reject writes, navigation, foreign paths, redirects and repeated sends."""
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
                and bool(CURSOR_ARGUMENT.fullmatch(arguments[0][0]))
                and bool(arguments[0][1])
                and request.redirected_from is None
                and request_allowed(request, self.allowed_origin) is None
            )
        except (BrowserError, ValueError, TypeError):
            eligible = False
        if eligible:
            self.sent = True
        return eligible

    def paused(self, connection, event):
        """Check every paused browser send, including each redirect destination."""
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
