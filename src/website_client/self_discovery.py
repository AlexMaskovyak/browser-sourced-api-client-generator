"""Find service definitions with bounded reads in an authenticated browser."""

import json
import re
import time
from collections.abc import Collection, Mapping
from typing import Any, Literal, Self
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import httpx
from graphql import get_introspection_query, parse

from .browser import NAVIGATION_TIMEOUT_MILLISECONDS, BrowserError, BrowserSession, origin
from .capture import MAX_NETWORK_BUFFER_BYTES, NetworkCapture
from .definitions import graphql_schema, openapi_document
from .discovery import AUTH, AUTH_OPERATION, DEFAULT_MAX_ENTRIES, MAX_CAPTURE_BODY_BYTES, route
from .operation_contracts import MAX_DOCUMENT_TOKENS
from .session_http import DEFAULT_HEADERS, MAX_SESSION_HEADER_VALUE_BYTES, BrowserLoginTransport, canonical

DEFAULT_MAX_PROBES = 12
DEFAULT_OBSERVE_SECONDS = 5
MAX_LINKS = 200
MAX_CANDIDATES = 50
MAX_AUTH_ORIGINS = 10
MAX_PROBES = 30
MAX_OBSERVE_SECONDS = 30
MAX_EXPLICIT_GRAPHQL_ENDPOINTS = 30
COMMON_DEFINITION_PATHS = (
    "/openapi.json",
    "/openapi.yaml",
    "/api/openapi.json",
    "/v3/api-docs",
    "/.well-known/openapi.json",
    "/swagger.json",
)
SCHEMA_PATH = re.compile(
    r"/(?:openapi(?:\.json|\.ya?ml)?|swagger\.json|schema\.(?:graphql|gql)|api-docs)$",
    re.I,
)


def validate_settings(max_probes, observe_seconds, graphql_endpoints):
    """Enforce probe/observation limits and reject GraphQL URLs with query values or auth paths."""
    if not 1 <= max_probes <= MAX_PROBES or not 1 <= observe_seconds <= MAX_OBSERVE_SECONDS:
        raise BrowserError("Use 1 to 30 probes and 1 to 30 observation seconds.")
    if len(graphql_endpoints) > MAX_EXPLICIT_GRAPHQL_ENDPOINTS:
        raise BrowserError("Supply at most 30 explicit GraphQL endpoints.")
    for endpoint in graphql_endpoints:
        origin(endpoint)
        if urlsplit(endpoint).query or AUTH.search(urlsplit(endpoint).path):
            raise BrowserError("GraphQL endpoints must not contain query values or authentication paths.")


def schema_url(base_url, href):
    """Accept only same-origin definition links without query credentials."""
    try:
        candidate = urljoin(base_url, href)
        parsed = urlsplit(candidate)
        if origin(candidate) != origin(base_url) or parsed.query or AUTH.search(parsed.path):
            return None
        return candidate if SCHEMA_PATH.search(parsed.path) else None
    except (BrowserError, ValueError, TypeError):
        return None


def graphql_request(request):
    """Recognize a GraphQL document without retaining variable or literal values."""
    try:
        if request.get("method") == "GET":
            payload = {key: values[0] for key, values in parse_qs(urlsplit(request["url"]).query).items()}
        else:
            text = request.get("postData", "")
            if not isinstance(text, str) or len(text.encode()) > MAX_CAPTURE_BODY_BYTES:
                return False
            payload = json.loads(text)
        if not isinstance(payload, dict) or not isinstance(payload.get("query"), str):
            return False
        if AUTH_OPERATION.search(str(payload.get("operationName", ""))):
            return False
        if len(payload["query"].encode()) > MAX_CAPTURE_BODY_BYTES:
            return False
        document = parse(payload["query"], max_tokens=MAX_DOCUMENT_TOKENS)
        return any(item.kind == "operation_definition" for item in document.definitions)
    except Exception:
        return False


class DiscoveryObserver:
    """Retain selected session headers by origin, never cookie or payload values."""

    def __init__(self, url):
        """Initialize in-memory header observation and bounded definition-candidate collections."""
        self.url = url
        self.origin = origin(url)
        self.headers = {}
        self.graphql_endpoints = []
        self.schema_links = []
        self.discovering = False

    def event(self, method: str, params: Mapping[str, Any], *, max_candidates: int = MAX_CANDIDATES) -> None:
        """Observe headers and, during discovery, query-free definition candidates.

        Ignore events from documents outside the website origin. Candidate collection
        can continue after storage fills for headers from new origins.

        Args:
            method: Chrome DevTools event name.
            params: Event payload with the document URL and request metadata.
            max_candidates: Maximum number of entries in each candidate list.
        """
        if method != "Network.requestWillBeSent":
            return
        try:
            if origin(params["documentURL"]) != self.origin:
                return
            request = params["request"]
            target_origin = origin(request["url"])
            self._record_headers(target_origin, request.get("headers", {}))
            if not self.discovering:
                return
            parsed = urlsplit(request["url"])
            if AUTH.search(parsed.path):
                return
            # Query strings can contain variables or tokens. They are not
            # forwarded to schema probes or persisted in the probe report.
            endpoint = urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", "", ""))
            if graphql_request(request) and endpoint not in self.graphql_endpoints and len(self.graphql_endpoints) < max_candidates:
                self.graphql_endpoints.append(endpoint)
            linked = schema_url(self.url, request["url"])
            if linked and linked not in self.schema_links and len(self.schema_links) < max_candidates:
                self.schema_links.append(linked)
        except (KeyError, BrowserError, TypeError, ValueError):
            return

    def _record_headers(
        self,
        target_origin: tuple[str, int],
        request_headers: Mapping[str, object],
        *,
        max_auth_origins: int = MAX_AUTH_ORIGINS,
        allowed_header_names: Collection[str] = DEFAULT_HEADERS,
        max_header_value_bytes: int = MAX_SESSION_HEADER_VALUE_BYTES,
    ) -> None:
        """Update the destination's session headers when storage allows it.

        Args:
            target_origin: HTTPS host and port of the observed request.
            request_headers: Header names and values from the browser event.
            max_auth_origins: Maximum number of origins with stored headers.
            allowed_header_names: Lowercase names of headers eligible for storage.
            max_header_value_bytes: Maximum UTF-8 byte length of a stored value.
        """
        if target_origin not in self.headers and len(self.headers) >= max_auth_origins:
            return

        selected = {}
        for name, value in request_headers.items():
            header_name = name.lower()
            if (
                header_name in allowed_header_names
                and isinstance(value, str)
                and len(value.encode()) <= max_header_value_bytes
                and "\r" not in value
                and "\n" not in value
            ):
                selected[header_name] = value

        if selected:
            self.headers.setdefault(target_origin, {}).update(selected)

    def clear(self):
        """Erase selected session header values while preserving discovered endpoint evidence."""
        self.headers.clear()


class SelfDiscovery:
    """Observe a reload, then fetch definitions without replaying business calls."""

    def __init__(
        self,
        session,
        observer,
        max_entries=DEFAULT_MAX_ENTRIES,
        max_probes=DEFAULT_MAX_PROBES,
        observe_seconds=DEFAULT_OBSERVE_SECONDS,
        graphql_endpoints=(),
        explorer=None,
    ):
        """Configure bounded observation and schema probes, optionally using guarded exploration."""
        validate_settings(max_probes, observe_seconds, graphql_endpoints)
        self.session = session
        self.observer = observer
        self.capture = NetworkCapture(session, max_entries, defer_bodies=explorer is not None)
        self.max_probes = max_probes
        self.observe_seconds = observe_seconds
        self.explicit_endpoints = list(graphql_endpoints)
        self.attempts = []
        self.explorer = explorer

    def _event(self, method, params):
        """Fan each browser event out to header observation, capture and optional exploration."""
        self.observer.event(method, params)
        self.capture.event(method, params)
        if self.explorer is not None:
            self.explorer.event(method, params)

    def _candidates(self):
        """Deduplicate explicit/observed GraphQL endpoints and bounded linked/common schema URLs."""
        candidates = [("graphql", value) for value in self.explicit_endpoints + self.observer.graphql_endpoints]
        links = self.session._page.locator("a[href], link[href]")
        for index in range(min(links.count(), MAX_LINKS)):
            value = schema_url(self.session._url, links.nth(index).get_attribute("href"))
            if value:
                candidates.append(("definition", value))
        candidates += [("definition", value) for value in self.observer.schema_links]
        candidates += [("definition", urljoin(self.session._url, path)) for path in COMMON_DEFINITION_PATHS]
        return list(dict.fromkeys(candidates))

    def _save_definition(self, response, kind, endpoint=None):
        """Validate a probe response, retain normalized definition provenance and return its kind."""
        text = response.text
        if kind == "graphql":
            value = graphql_schema(text)
            definition_kind = "graphql-schema"
        else:
            try:
                value = json.dumps(openapi_document(text), indent=2) + "\n"
                definition_kind = "openapi"
            except BrowserError:
                value = graphql_schema(text)
                definition_kind = "graphql-schema"
        self.capture.discovery.record_definition(definition_kind, value, endpoint)
        if kind == "graphql" and endpoint:
            self.capture.discovery.graphql_endpoints.add(endpoint)
        return definition_kind

    def _probe(self, kind: Literal["graphql", "definition"], endpoint: str, *, max_capture_body_bytes: int = MAX_CAPTURE_BODY_BYTES) -> None:
        """Attempt one definition read or introspection request and record a sanitized outcome.

        Borrow the authenticated session, forbid redirects and retries, and retain only
        bounded response evidence rather than diagnostics or authentication values.

        Args:
            kind: Use `definition` for a document GET or `graphql` for fixed introspection.
            endpoint: HTTPS candidate address to query once.
            max_capture_body_bytes: Maximum number of body bytes retained from the schema probe.
        """
        base, path, _parameters = route(endpoint)
        attempt = {"endpoint": base + path, "kind": kind, "outcome": "request_failed"}
        self.attempts.append(attempt)
        method = "POST" if kind == "graphql" else "GET"
        payload = {"operationName": "IntrospectionQuery", "query": get_introspection_query()} if kind == "graphql" else None
        try:
            headers = self.observer.headers.get(origin(endpoint), {})
            transport = _SchemaProbeTransport.for_probe(self.session, kind, endpoint, headers)
            with httpx.Client(transport=transport, follow_redirects=False) as client:
                request = client.build_request(method, endpoint, json=payload) if payload else client.build_request(method, endpoint)
                response = client.send(request)
            attempt["status"] = response.status_code
            self.capture.discovery.add(
                {
                    "request": {
                        "url": endpoint,
                        "method": method,
                        "postData": {"text": json.dumps(payload) if payload else ""},
                    },
                    "response": {
                        "status": response.status_code,
                        "content": {
                            "mimeType": response.headers.get("content-type"),
                            "text": response.text if len(response.content) <= max_capture_body_bytes else "",
                        },
                    },
                }
            )
            if 300 <= response.status_code < 400:
                attempt["outcome"] = "redirect_blocked"
            elif response.status_code in {401, 403}:
                attempt["outcome"] = "unauthorized"
            elif response.status_code == 404:
                attempt["outcome"] = "not_found"
            elif not 200 <= response.status_code < 300:
                attempt["outcome"] = "http_error"
            else:
                try:
                    attempt["definitionKind"] = self._save_definition(response, kind, endpoint)
                    attempt["outcome"] = "found"
                except BrowserError:
                    attempt["outcome"] = "schema_unavailable" if kind == "graphql" else "invalid_definition"
        except BrowserError:
            # No server diagnostics, response bodies or authentication values
            # belong in this report. A failed probe is never retried.
            pass

    def run(self):
        """Observe a reload or guarded exploration, then probe a bounded candidate prefix.

        Return discovery and coverage limits; always restore the prior event listener,
        stop exploration and erase observed session headers.
        """
        connection = self.session._connection
        previous = connection.on_event
        self.observer.discovering = True
        connection.on_event = self._event
        try:
            connection.call(
                "Network.enable",
                {
                    "maxTotalBufferSize": MAX_NETWORK_BUFFER_BYTES,
                    "maxResourceBufferSize": MAX_CAPTURE_BODY_BYTES,
                    "maxPostDataSize": MAX_CAPTURE_BODY_BYTES,
                },
            )
            exploration = None
            if self.explorer is not None:
                exploration = self.explorer.run(self.capture, self.observer)
            else:
                self.session._page.reload(wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MILLISECONDS)
                deadline_seconds = time.monotonic() + self.observe_seconds
                while time.monotonic() < deadline_seconds:
                    self.session._check()
                    self.capture.drain()
            candidates = self._candidates()
            if self.explorer is not None:
                self.explorer.freeze()
            for kind, endpoint in candidates[: self.max_probes]:
                self.session._check()
                self._probe(kind, endpoint)
            self.capture.drain()
            result = self.capture.discovery
            result.omitted += len(self.capture.pending)
            result.capture_failures += self.capture.body_failures
            report = {
                "probes": self.attempts,
                "maxProbes": self.max_probes,
                "observeSeconds": self.observe_seconds,
                "candidatesNotProbed": max(0, len(candidates) - len(self.attempts)),
                "linksTruncated": self.session._page.locator("a[href], link[href]").count() > MAX_LINKS,
                "observationLimitReached": len(self.observer.headers) >= MAX_AUTH_ORIGINS
                or len(self.observer.graphql_endpoints) >= MAX_CANDIDATES
                or len(self.observer.schema_links) >= MAX_CANDIDATES,
                "completeServiceCoverage": False,
                "businessOperationsReplayed": False,
            }
            if exploration is not None:
                report["exploration"] = exploration
            return result, report
        finally:
            if self.explorer is not None:
                self.explorer.close()
            self.session._connection.on_event = previous
            self.observer.discovering = False
            self.observer.clear()


class _SchemaProbeTransport(BrowserLoginTransport):
    """Run fixed repository-owned schema probes after exploration removes the active document.

    This adapter is never copied into generated clients. Its explicit probe factory
    preserves discovery's separate-target mechanism without changing normal reads.
    """

    @classmethod
    def for_probe(cls, session: BrowserSession, kind: Literal["graphql", "definition"], endpoint: str, headers: Mapping[str, str]) -> Self:
        """Borrow one session for a selected definition GET or the fixed introspection POST.

        Args:
            session: Open signed-in browser session to borrow.
            kind: Use `definition` for a document GET or `graphql` for fixed introspection.
            endpoint: Exact HTTPS probe destination.
            headers: Observed application headers that may be needed by the probe.
        """
        if type(kind) is not str or kind not in {"graphql", "definition"}:
            raise BrowserError("Unsupported schema probe kind.")
        method = "POST" if kind == "graphql" else "GET"
        transport = cls.for_session(session, endpoint, method, headers)
        transport._probe_kind = kind
        transport._probe_endpoint = canonical(httpx.URL(endpoint))
        return transport

    def _validate_request(self, request: httpx.Request) -> bytes:
        """Reject endpoint changes or any body outside the internally constructed schema probe.

        Args:
            request: HTTPX request that must match the configured probe.
        """
        kind = getattr(self, "_probe_kind", None)
        if kind not in {"graphql", "definition"} or canonical(request.url) != getattr(self, "_probe_endpoint", None):
            raise BrowserError("Request is outside the selected schema probe.")
        body = super()._validate_request(request)
        if kind == "definition" and (request.method != "GET" or body):
            raise BrowserError("Schema documents require an empty GET request.")
        if kind == "definition":
            return body

        try:
            payload = json.loads(body)
        except Exception:
            raise BrowserError("Schema introspection requires its fixed request document.") from None
        expected = {"operationName": "IntrospectionQuery", "query": get_introspection_query()}
        if request.method != "POST" or payload != expected:
            raise BrowserError("Schema introspection requires its fixed request document.")
        return body

    def _is_page_read(self, request: httpx.Request, request_body_bytes: bytes) -> bool:
        """Select the existing separate target only for an already validated fixed probe.

        Args:
            request: Validated HTTPX probe request.
            request_body_bytes: Validated probe body as raw bytes.
        """
        return False
