"""Capture the page's natural JSON reads before the login navigation starts."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .browser import BrowserError, origin
from .capture import NetworkCapture
from .definitions import openapi_document
from .discovery import Discovery, route, safe_query
from .har_inference import infer_har
from .openapi_generation import inferred_read_name


@dataclass(frozen=True)
class LoginCaptureResult:
    """One upstream-inferred definition and its sanitized supporting files."""

    definition: dict | None
    evidence: dict[str, str]


class LoginCapture:
    """Capture same-origin GETs, then infer APIs from HAR entries with successful JSON object responses."""

    def __init__(self, session):
        """Construct a passive capture collector for the session without installing a listener."""
        self.session = session
        self.capture = NetworkCapture(session)
        self.channel_seen = False

    def event(self, method, params):
        """Capture eligible same-origin literal GET reads and discard reused excluded IDs.

        The listener is installed before login navigation. The session connection becomes
        available only after browser startup, so refresh it on each event before forwarding
        response and completion events to the collector.
        """
        self.capture.connection = self.session._connection
        if method in {"Network.webSocketCreated", "Network.webTransportCreated"}:
            self.channel_seen = True
        if method == "Network.requestWillBeSent" and not self._eligible_request(params):
            # A redirect can reuse an ID. Never pair an allowed request with
            # a later cross-origin or otherwise excluded response body.
            previous = self.capture.pending.pop(params.get("requestId"), None)
            if previous:
                self.capture.pending_bytes -= previous.get("_bytes", 0)
            return
        self.capture.event(method, params)

    def _eligible_request(self, params):
        """Return whether the browser request is a same-origin literal JSON-read candidate."""
        request = params.get("request", {})
        try:
            return (
                request.get("method") == "GET"
                and params.get("type") in {"Fetch", "XHR"}
                and origin(request.get("url")) == self.session._origin
                and _literal_read(request.get("url"))
            )
        except BrowserError:
            return False

    def follow_next(self):
        """After confirmed sign-in, follow one safely guarded continuation control."""
        from .login_pagination import follow_next

        follow_next(self.session, self.capture, lambda: self.channel_seen)

    def finish(self):
        """Infer contracts offline from completed, sanitized successful JSON reads."""
        self.capture.connection = self.session._connection
        self.capture.drain()
        eligible_reads = Discovery()
        eligible_entries = (entry for entry in self.capture.discovery.entries if _successful_json_object(entry))
        for entry in eligible_entries:
            eligible_reads.add(entry)
        if not eligible_reads.entries:
            return LoginCaptureResult(None, {})
        files = {"capture.har": eligible_reads.har_text()}
        definition, diagnostics = infer_har(files["capture.har"])
        definition = _public_definition(definition)
        if not definition["paths"]:
            return LoginCaptureResult(None, {})
        files["inference.json"] = json.dumps(diagnostics, indent=2, sort_keys=True) + "\n"
        return LoginCaptureResult(definition, files)


def _successful_json_object(entry: Mapping[str, Any]) -> bool:
    """Return whether a sanitized HAR entry has a successful JSON object response.

    Args:
        entry: Recorder entry with a response status and content fields.

    Returns:
        True for a 2xx response with a JSON media type and a decoded object.
        Return False if the body is missing, invalid or another JSON type.
    """
    # Reject replies that are unsuitable for JSON object inference before parsing.
    response = entry["response"]
    content = response["content"]
    if not 200 <= response["status"] < 300:
        return False
    media_type = content["mimeType"]
    is_json_media_type = media_type == "application/json" or media_type.endswith("+json")
    if not is_json_media_type:
        return False
    try:
        body = json.loads(content.get("text", ""))
    except ValueError:
        return False
    return isinstance(body, dict)


def _literal_read(url):
    """Return whether the URL has a literal route and unique, safely retained query names."""
    try:
        _, path, parameters = route(url)
        parsed = urlsplit(url)
        query_names = [name for name, _ in parse_qsl(parsed.query, keep_blank_values=True)]
        return (
            not parameters
            and path == parsed.path
            and re.fullmatch(r"/[A-Za-z0-9._~/-]*", path)
            and len(query_names) == len(set(query_names))
            and set(query_names) == set(safe_query(url))
        )
    except (BrowserError, ValueError):
        return False


def _public_definition(definition: dict[str, Any]) -> dict[str, Any]:
    """Give inferred GETs deterministic route names and preserve query wire names.

    Args:
        definition: Inferred OpenAPI document to update and validate.
    """
    paths = {}
    operation_names = set()
    for path, item in sorted(definition.get("paths", {}).items()):
        operation = item.get("get")
        if not isinstance(operation, dict) or "{" in path:
            continue
        name = inferred_read_name(path, operation_names)
        operation_names.add(name)
        operation["operationId"] = name
        for parameter in item.get("parameters", []) + operation.get("parameters", []):
            if parameter.get("in") == "query":
                parameter["schema"] = {"type": "string"}
                # Observation establishes a name, not whether omission is valid.
                parameter["required"] = False
        paths[path] = {**item, "get": operation}
    definition["paths"] = paths
    definition["x-discovery-inferred"] = True
    definition["x-discovery-limitations"] = "Observed successful JSON GETs only; field presence and complete service coverage are unknown."
    return openapi_document(definition)
