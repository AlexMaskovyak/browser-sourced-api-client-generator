"""Turn browser observations or HAR entries into bounded, sanitized definitions."""

import base64
import hashlib
import json
import math
import os
import re
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.client import HTTPS_PORT
from pathlib import Path
from typing import Any, NamedTuple, NotRequired, TypedDict
from urllib.parse import parse_qsl, quote, unquote, unquote_to_bytes, urlencode, urlsplit

import yaml
from graphql import parse, print_ast, separate_operations
from graphql.language.ast import DocumentNode
from graphql.language.visitor import Visitor, visit

from .browser import BrowserError, origin
from .definitions import graphql_schema, openapi_document
from .graphql_approvals import AUTH_OPERATION, ApprovalCapture, approval_candidate
from .graphql_downloads import DownloadCapture
from .operation_contracts import MAX_DOCUMENT_TOKENS, document_text
from .operation_requests import sanitized_graphql_body
from .source_evidence import (
    MASKED_PATH_SEGMENT,
    RouteKey,
    SampleStructure,
    ScriptReference,
    ShapeVariants,
    capture_time,
    exchange_id,
    sample_fingerprint,
    unresolved_urls,
)

MAX_CAPTURE_BODY_BYTES = 1024 * 1024
ENDPOINT_ID_HEX_CHARACTERS = 12
MAX_HAR_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 1000
MAX_CAPTURE_ENTRIES = 10_000
# Use the same traversal budget for inferred shapes and their redacted samples,
# so deeply nested or wide responses cannot inflate the portable report.
MAX_SAMPLE_NESTING_DEPTH = 16
MAX_SAMPLE_ARRAY_ITEMS = 20
MAX_SAMPLE_OBJECT_FIELDS = 100
MIN_ANONYMIZED_SEGMENT_CHARACTERS = 32
MAX_HTTP_VERSION_CHARACTERS = 16
MAX_ENTRY_DURATION_MILLISECONDS = 3_600_000
AUTH = re.compile(r"(?:^|[/_.-])(login|log_in|sign_in|signin|sign-in|oauth|token|password|credential|authorize|authentication|session)(?:$|[/_.-])", re.I)
FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")
HEX_RECORD_ID = re.compile(r"[0-9a-f]{24}", re.IGNORECASE)
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f-]{27,}$", re.I)


class SanitizedRoute(NamedTuple):
    """Describe an HTTPS request without query values or identified record IDs."""

    origin: str
    path: str
    parameters: list[str]


def route(
    url: str,
    *,
    authentication_path: re.Pattern[str] = AUTH,
    hex_record_id: re.Pattern[str] = HEX_RECORD_ID,
    uuid_pattern: re.Pattern[str] = UUID,
    min_anonymized_characters: int = MIN_ANONYMIZED_SEGMENT_CHARACTERS,
    default_https_port: int = HTTPS_PORT,
    masked_segment_pattern: re.Pattern[str] = MASKED_PATH_SEGMENT,
) -> SanitizedRoute:
    """Validate a nonauthentication URL and replace likely identifier segments with parameters.

    Return the canonical HTTPS origin, sanitized path and parameter names in path order.
    Raise BrowserError for invalid HTTPS URLs or ValueError for authentication paths.

    Args:
        url: HTTPS request URL before redaction.
        authentication_path: Pattern for excluded authentication paths, default AUTH.
        hex_record_id: Pattern identifying hexadecimal record IDs, default HEX_RECORD_ID.
        uuid_pattern: Pattern identifying UUIDs, default UUID.
        min_anonymized_characters: Length at which any segment is masked, default 32 characters.
        default_https_port: Explicit HTTPS port to omit from the origin, default 443.
        masked_segment_pattern: Pattern for previously masked segments, default MASKED_PATH_SEGMENT.
    """
    origin(url)
    parsed = urlsplit(url)
    if authentication_path.search(parsed.path):
        raise ValueError()
    # Normalize explicit default ports while keeping other legacy route spellings.
    base = f"https://{parsed.netloc.lower()}"
    if parsed.port == default_https_port:
        base, _, _ = base.rpartition(":")
    segments, parameters = [], []
    for index, raw in enumerate(parsed.path.split("/")):
        segment = unquote(raw)
        # Keep placeholders from previously sanitized HAR entries as they are.
        existing_parameter = masked_segment_pattern.fullmatch(segment) is not None
        if existing_parameter:
            segments.append(segment)
            parameters.append(segment[1:-1])
            continue

        looks_like_identifier = segment.isdigit() or uuid_pattern.match(segment) is not None or hex_record_id.fullmatch(segment) is not None
        needs_masking = looks_like_identifier or len(segment) >= min_anonymized_characters or "@" in segment
        if needs_masking:
            name = f"id_{index}"
            segments.append("{" + name + "}")
            parameters.append(name)
        else:
            segments.append(quote(segment, safe="-._~"))
    path = "/".join(segments) or "/"
    return SanitizedRoute(base, path, parameters)


def collection_record_ids(body):
    """Hash IDs from bounded record arrays without retaining their private values."""
    arrays = []
    if isinstance(body, list):
        arrays = [body]
    elif isinstance(body, dict):
        arrays = [value for _key, value in _sample_fields(body) if isinstance(value, list)]
    return {
        hashlib.sha256(str(record["id"]).encode()).digest()
        for records in arrays
        for record in records[:MAX_SAMPLE_ARRAY_ITEMS]
        if isinstance(record, dict) and type(record.get("id")) in {str, int} and str(record["id"])
    }


def safe_query(url):
    """Return unique valid query field names, excluding authentication-related names and values."""
    return sorted({key for key, _value in parse_qsl(urlsplit(url).query) if FIELD.fullmatch(key) and not AUTH.search(key)})


def mime(value):
    """Normalize a valid media type, falling back to application/octet-stream."""
    result = str(value or "").split(";", 1)[0].strip().lower()
    return result if re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", result) else "application/octet-stream"


def _sample_fields(value):
    """Yield valid field names only within the bounded prefix of a sampled object."""
    return ((name, field_value) for name, field_value in list(value.items())[:MAX_SAMPLE_OBJECT_FIELDS] if FIELD.fullmatch(name))


def shape(value, depth=0):
    """Infer bounded JSON type structure from samples without asserting field requirements."""
    if depth > MAX_SAMPLE_NESTING_DEPTH:
        return {}
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if isinstance(value, str):
        return {"type": "string"}
    if isinstance(value, list):
        types = {json.dumps(shape(item, depth + 1), sort_keys=True) for item in value[:MAX_SAMPLE_ARRAY_ITEMS]}
        if not types:
            items = {}
        elif len(types) == 1:
            items = json.loads(next(iter(types)))
        else:
            items = {"anyOf": [json.loads(item) for item in sorted(types)]}
        return {"type": "array", "items": items}
    if isinstance(value, dict):
        return {
            "type": "object",
            "properties": {key: shape(item, depth + 1) for key, item in _sample_fields(value)},
        }
    return {}


def redact(value, depth=0):
    """Replace scalar values with type-preserving placeholders within the sampling budget."""
    if depth > MAX_SAMPLE_NESTING_DEPTH:
        return None
    if isinstance(value, dict):
        return {key: redact(item, depth + 1) for key, item in _sample_fields(value)}
    if isinstance(value, list):
        return [redact(item, depth + 1) for item in value[:MAX_SAMPLE_ARRAY_ITEMS]]
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return 0
    if isinstance(value, float):
        return 0.0
    return None if value is None else "[REDACTED]"


def json_body(raw):
    """Parse bounded JSON text, returning None for invalid, oversized or deeply nested input."""
    if not isinstance(raw, str) or len(raw.encode()) > MAX_CAPTURE_BODY_BYTES:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


class LiteralCheck(Visitor):
    found = False

    def enter(self, node, *_args):
        """Flag GraphQL scalar literals so documents containing values are not exported."""
        if node.kind in {
            "string_value",
            "int_value",
            "float_value",
            "enum_value",
            "boolean_value",
        }:
            self.found = True


class _CapturedOperation(TypedDict):
    """Sanitized GraphQL declaration used in a discovery report."""

    name: str
    kind: str
    document: str | None
    variables: dict[str, str]
    postFields: NotRequired[list[str]]


def operation(
    payload: object,
    *,
    include_authorization_candidate: bool = False,
    max_query_bytes: int = MAX_CAPTURE_BODY_BYTES,
    max_document_tokens: int = MAX_DOCUMENT_TOKENS,
    authentication_name: re.Pattern[str] = AUTH_OPERATION,
) -> _CapturedOperation | None:
    """Describe one selected named, nonauthentication GraphQL operation.

    Reject ambiguous or invalid documents; preserve variable types but omit exported
    document text whenever any definition contains a scalar literal.

    Args:
        payload: Decoded browser request body or query parameters before validation.
        include_authorization_candidate: Include an eligible approval mutation for private correlation.
        max_query_bytes: Maximum captured GraphQL document size in UTF-8 bytes.
        max_document_tokens: Maximum number of GraphQL tokens the parser may read.
        authentication_name: Pattern identifying authentication operation names.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("query"), str):
        return None
    query_text = payload["query"]
    if len(query_text.encode()) > max_query_bytes:
        return None
    try:
        document = parse(query_text, max_tokens=max_document_tokens)
        operation_definitions = (item for item in document.definitions if item.kind == "operation_definition")
        operations = list(operation_definitions)
        if any(item.name is None for item in operations):
            return None
        name = payload.get("operationName")
        if name:
            selected = next(
                (item for item in operations if item.name and item.name.value == name),
                None,
            )
        elif len(operations) == 1:
            selected = operations[0]
        else:
            # Multiple operations require an explicit operationName to choose safely.
            selected = None
        if selected is None or selected.name is None:
            return None
        is_authentication_operation = authentication_name.search(selected.name.value) is not None
        if is_authentication_operation and (not include_authorization_candidate or not approval_candidate(document, selected)):
            return None
        checker = LiteralCheck()
        visit(document, checker)
        selected_definitions = None
        unrelated_authentication_operations = (item for item in operations if item is not selected and authentication_name.search(item.name.value))
        if any(unrelated_authentication_operations):
            selected_definitions = separate_operations(document)[selected.name.value].definitions
        declaration: _CapturedOperation = {
            "name": selected.name.value,
            "kind": selected.operation.value,
            "document": None if checker.found else document_text(document, selected_definitions),
            "variables": {item.variable.name.value: print_ast(item.type) for item in selected.variable_definitions},
        }
        standard_post_fields = (key for key in payload if key in {"operationName", "query", "variables"})
        fields = list(standard_post_fields)
        if "query" in fields:
            declaration["postFields"] = fields
        return declaration
    except Exception:
        return None


def _contains_graphql_query(payload):
    """Detect a query key in a single payload or batched payload without validating its syntax."""
    if isinstance(payload, list):
        return any(isinstance(item, dict) and "query" in item for item in payload)
    return isinstance(payload, dict) and "query" in payload


def _response_body(content, content_type):
    """Decode bounded base64 content and parse JSON or YAML when supported.

    Return parsed data and source text; an unreadable body can still contribute
    response status and media-type evidence.
    """
    raw_text = content.get("text", "")
    if content.get("encoding") == "base64" and isinstance(raw_text, str):
        if len(raw_text) <= MAX_CAPTURE_BODY_BYTES:
            try:
                raw_text = base64.b64decode(raw_text, validate=True).decode()
            except ValueError:
                raw_text = ""

    body = json_body(raw_text)
    if body is None and "yaml" in content_type and isinstance(raw_text, str):
        if len(raw_text.encode()) <= MAX_CAPTURE_BODY_BYTES:
            try:
                body = yaml.safe_load(raw_text)
            except Exception:
                # An unreadable body still supplies the HTTP status and content type.
                pass
    return body, raw_text


class _ResponseSample(TypedDict):
    """Response description and schema for each observed media type."""

    description: str
    content: dict[str, ShapeVariants]


class _RouteSamples(TypedDict):
    """Request and response evidence combined when multiple paths resolve to one route."""

    queryParameters: list[str]
    requestBodyUnmodeled: NotRequired[bool]
    requestSchema: NotRequired[ShapeVariants]
    responses: dict[str, _ResponseSample]


class _ResponseVariants(NamedTuple):
    """Pair indexed response shapes with their OpenAPI status and media type."""

    status: str
    media_type: str
    variants: ShapeVariants


class _TrackedRequest(NamedTuple):
    """Locate a retained HAR entry and its route-independent sample digest."""

    index: int
    fingerprint: str


class _CollectionKey(NamedTuple):
    """Identify a concrete collection without retaining its original path."""

    origin: str
    path_digest: bytes


class _PathSegment(NamedTuple):
    """Locate one segment and the concrete collection that could identify it."""

    index: int
    collection: _CollectionKey
    record_digest: bytes


class _PathProof(NamedTuple):
    """Keep digests for the concrete path and its segments before masking."""

    collection: _CollectionKey
    segments: tuple[_PathSegment, ...]


def _path_proof(url: str, origin: str) -> _PathProof:
    """Return path identity digests for collection matching, without retaining raw URL values.

    Args:
        url: Original request URL that has passed route validation.
        origin: Canonical origin returned by route.
    """
    raw_path = urlsplit(url).path.rstrip("/")
    prefix = hashlib.sha256()
    segments = []
    for index, raw_segment in enumerate(raw_path.split("/")):
        # Frame each segment so an encoded slash cannot change the path boundary.
        segment = unquote_to_bytes(raw_segment)
        if segment:
            collection = _CollectionKey(origin, prefix.digest())
            record_digest = hashlib.sha256(segment).digest()
            segments.append(_PathSegment(index, collection, record_digest))
        prefix.update(len(segment).to_bytes(4, "big"))
        prefix.update(segment)
    collection = _CollectionKey(origin, prefix.digest())
    return _PathProof(collection, tuple(segments))


class _ObservedRoute(NamedTuple):
    """Keep separate observations that may resolve differently despite the same initial mask."""

    route: RouteKey
    proof: _PathProof | None


@dataclass
class _ObservedSamples:
    """Accumulate the original samples and keep the details needed to render them again."""

    endpoint: dict[str, Any]
    exchange_ids: set[str] = field(default_factory=set)
    requests: list[_TrackedRequest] = field(default_factory=list)


class Discovery:
    def __init__(self, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        """Initialize an empty capture or raise BrowserError for an invalid entry limit.

        Args:
            max_entries: Sanitized HAR entry limit from 1 through 10,000, default 1,000.
        """
        # Limit both the retained entries and the evidence indexed for later reconciliation.
        self._validate_entry_limit(max_entries)
        self.max_entries = max_entries
        self.entries = []
        self._observed_routes: dict[_ObservedRoute, _ObservedSamples] = {}
        self._resolved_exchange_ids: dict[RouteKey, set[str]] = {}
        self._resolved_endpoints: dict[RouteKey, dict[str, Any]] = {}
        self._routes_dirty = False
        self._script_hints: dict[_ObservedRoute | None, set[ScriptReference]] = {}
        self.documents = {}
        self.definitions = {}
        self.definition_sources = {}
        self.document_sources = {}
        self.document_declarations = {}
        self.graphql_endpoints = set()
        # Creation alone cannot prove a collection. Keep unconfirmed digests separate.
        self.collection_ids: dict[_CollectionKey, set[bytes]] = {}
        self._pending_creations: dict[_CollectionKey, set[bytes]] = {}
        self._confirmed_rest_paths: set[_CollectionKey] = set()
        self._approvals = ApprovalCapture()
        self._downloads = DownloadCapture()
        self.omitted = 0
        self.failures = 0
        self.capture_failures = 0

    @staticmethod
    def _validate_entry_limit(max_entries: int, *, maximum: int = MAX_CAPTURE_ENTRIES) -> None:
        """Raise BrowserError if the capture size is not a positive integer within the limit.

        Args:
            max_entries: Requested number of retained entries.
            maximum: Inclusive upper bound, default 10,000 entries.
        """
        valid_limit = isinstance(max_entries, int) and 1 <= max_entries <= maximum
        if not valid_limit:
            raise BrowserError(f"--max-entries must be between 1 and {maximum}.")

    def add(
        self,
        entry: Mapping[str, Any],
        *,
        authentication_name: re.Pattern[str] = AUTH_OPERATION,
        max_script_bytes: int = MAX_CAPTURE_BODY_BYTES,
        max_http_version_characters: int = MAX_HTTP_VERSION_CHARACTERS,
        max_entry_duration_milliseconds: int = MAX_ENTRY_DURATION_MILLISECONDS,
    ) -> None:
        """Sanitize one observed exchange and accumulate inferred endpoint and schema evidence.

        Strip headers, cookies and values before retaining HAR entries. Invalid or over-limit
        observations count as omissions; successful responses may supply real definitions.

        Args:
            entry: Original browser or imported HAR exchange before redaction.
            authentication_name: Pattern identifying authentication operations kept out of public evidence, default AUTH_OPERATION.
            max_script_bytes: Nonnegative script inspection limit in bytes, default 1 MiB.
            max_http_version_characters: HTTP version character cap, default 16.
            max_entry_duration_milliseconds: Nonnegative duration cap in milliseconds, default 3,600,000.
        """
        if len(self.entries) >= self.max_entries:
            self.omitted += 1
            return
        try:
            # Validate timing before recording even a candidate endpoint or collection.
            started_at = capture_time(entry.get("startedDateTime"))
            duration = self._duration(entry, max_entry_duration_milliseconds)

            # Classify the request before using response IDs as REST evidence.
            request, response = entry["request"], entry.get("response", {})
            base, path, path_params = route(request["url"])
            method = request["method"].upper()
            if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
                raise ValueError()
            query_names = safe_query(request["url"])
            post = request.get("postData", {})
            payload = json_body(post.get("text", ""))
            if method == "GET" and payload is None:
                parts = dict(parse_qsl(urlsplit(request["url"]).query))
                if "query" in parts:
                    payload = parts
            graphql = operation(payload, include_authorization_candidate=True, authentication_name=authentication_name)
            authorization_candidate = graphql and authentication_name.search(graphql["name"])
            graphql_unknown = not graphql and _contains_graphql_query(payload)
            if graphql or graphql_unknown:
                self.graphql_endpoints.add(request["url"])
            content = response.get("content", {})
            status = int(response.get("status", 0))
            if not 0 <= status <= 599:
                raise ValueError()
            response_mime = mime(content.get("mimeType"))
            body, raw = _response_body(content, response_mime)
            binary_response = response_mime in {"application/pdf", "application/octet-stream"}
            response_record_id = None
            if "json" in response_mime and isinstance(body, dict) and type(body.get("id")) in {str, int}:
                response_record_id = str(body["id"]) or None
            is_rest_exchange = not graphql and not graphql_unknown
            is_rest_read = is_rest_exchange and method == "GET"
            successful = HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES
            fresh_source = entry.get("_sanitized") is not True

            # Index collections by the concrete path, not by the mask that happened to exist on arrival.
            proof = None
            if is_rest_exchange:
                proof = _path_proof(request["url"], base)
                if fresh_source and successful:
                    self._record_collection(proof.collection, method, status, response_mime, body, response_record_id)

            # Group evidence by origin and operation even when two paths match.
            operation_name = graphql["name"] if graphql else ""
            if graphql_unknown:
                endpoint_key = RouteKey.unmodeled(base, path, method)
            else:
                endpoint_key = RouteKey(base, path, method, operation_name)
            observed_route = _ObservedRoute(endpoint_key, proof)
            observed = self._observed_routes.get(observed_route)
            if observed is None:
                endpoint = {
                    "origin": base,
                    "path": path,
                    "method": method,
                    "queryParameters": [],
                    "pathParameters": path_params,
                    "responses": {},
                    "observations": 0,
                    "graphql": None if authorization_candidate else graphql,
                    "graphqlUnmodeled": bool(graphql_unknown or authorization_candidate),
                    "liveVerified": False,
                }
                observed = _ObservedSamples(endpoint)
                self._observed_routes[observed_route] = observed
            endpoint = observed.endpoint
            self._routes_dirty = True
            if post.get("text") and payload is None:
                endpoint["requestBodyUnmodeled"] = True
            # Count the raw structure before converting text and binary responses to OpenAPI types.
            request_shape = shape(payload)
            response_shape = shape(body)
            sample = SampleStructure(query_names, request_shape, status, response_mime, response_shape)
            fingerprint = sample_fingerprint(entry, sample, started_at)
            observation_id = exchange_id(endpoint_key, fingerprint)
            observed.exchange_ids.add(observation_id)
            include_body = payload is not None and (not graphql or authorization_candidate)
            self._record_shapes(endpoint, sample, include_body, binary_response, body is None)

            if graphql and graphql["document"] and not authorization_candidate:
                digest = hashlib.sha256(graphql["document"].encode()).hexdigest()
                self.documents[digest] = graphql["document"]
                self.document_sources.setdefault(digest, set()).add(request["url"])

            safe_url = base + quote(path, safe="/%-._~")
            if query_names:
                safe_url += "?" + urlencode([(key, "[REDACTED]") for key in query_names])
            request_version = str(request.get("httpVersion", ""))[:max_http_version_characters]
            response_version = str(response.get("httpVersion", ""))[:max_http_version_characters]
            versions = {"HTTP/1.0", "HTTP/1.1", "HTTP/2.0", "HTTP/3.0"}
            safe_request = {
                "method": method,
                "url": safe_url,
                "httpVersion": request_version if request_version in versions else "",
                "headers": [],
                "cookies": [],
                "queryString": [{"name": key, "value": "[REDACTED]"} for key in query_names],
                "headersSize": -1,
                "bodySize": -1,
            }
            if payload is not None:
                body_text = sanitized_graphql_body(graphql) if graphql and not authorization_candidate else json.dumps(redact(payload))
                safe_request["postData"] = {"mimeType": "application/json", "text": body_text}
            elif post.get("text"):
                safe_request["_bodyOmitted"] = True
            safe_response = {
                "status": status,
                "statusText": "",
                "httpVersion": response_version if response_version in versions else "",
                "headers": [],
                "cookies": [],
                "redirectURL": "",
                "headersSize": -1,
                "bodySize": -1,
                "content": {"size": 0, "mimeType": response_mime},
            }
            if body is not None:
                safe_response["content"]["text"] = json.dumps(redact(body))
            safe_response["content"]["size"] = len(safe_response["content"].get("text", "").encode())
            # Supply the mandatory HAR time only after computing the observation identity.
            started = started_at or datetime.now(timezone.utc).isoformat()
            self.entries.append(
                {
                    "_exchangeId": observation_id,
                    "startedDateTime": started,
                    "time": duration,
                    "request": safe_request,
                    "response": safe_response,
                    "cache": {},
                    "timings": {"send": 0, "wait": duration, "receive": 0},
                    "_timingsEstimated": True,
                    "_sanitized": True,
                }
            )
            # Index retained REST requests, but require a successful read to prove a terminal ID.
            if observed_route.proof is not None:
                index = len(self.entries) - 1
                observed.requests.append(_TrackedRequest(index, fingerprint))
                can_confirm_terminal = is_rest_read and fresh_source and successful
                if can_confirm_terminal:
                    confirmed = _confirms_terminal(observed_route.proof, binary_response, response_record_id)
                    if confirmed:
                        # A confirmed nested read also makes its concrete ancestors eligible for collection masking.
                        proof = observed_route.proof
                        self._confirmed_rest_paths.add(proof.collection)
                        ancestors = (segment.collection for segment in proof.segments)
                        self._confirmed_rest_paths.update(ancestors)
            if graphql and graphql["document"]:
                self._approvals.observe(graphql, payload, body, status, base + path, request["url"], endpoint, safe_request)
            self._downloads.observe(graphql, payload, body, status, request["url"], method, response_mime, endpoint, response.get("headers", []))
            # Script hints do not count as observed operations.
            if successful:
                readable_script = "javascript" in response_mime and isinstance(raw, str)
                within_budget = readable_script and len(raw.encode()) <= max_script_bytes
                if within_budget:
                    script_location = base + path
                    self.record_script_hints(raw, request["url"], script_location)
                self._record_response_definition(request["url"], response_mime, body, raw)
        except Exception:
            self.omitted += 1

    @staticmethod
    def _duration(entry: Mapping[str, Any], limit_ms: int) -> float:
        """Clamp a HAR duration to zero through the supplied limit or reject nonfinite values.

        Args:
            entry: Exchange with an optional numeric time in milliseconds, default zero.
            limit_ms: Nonnegative upper bound in milliseconds.
        """
        # Reject nonfinite values before clamping so they never enter JSON.
        elapsed_ms = float(entry.get("time", 0))
        if not math.isfinite(elapsed_ms):
            raise ValueError("Invalid HAR duration")
        nonnegative_ms = max(0, elapsed_ms)
        return min(nonnegative_ms, limit_ms)

    def _record_collection(self, collection: _CollectionKey, method: str, status: int, media_type: str, body: object, record_id: str | None) -> None:
        """Accumulate evidence for a concrete REST collection and any earlier creations.

        Args:
            collection: Origin and digest of the request path.
            method: Uppercase HTTP method for a successful REST exchange.
            status: Completed HTTP status code.
            media_type: Normalized response media type.
            body: Parsed response body before redaction.
            record_id: Top-level scalar ID from a JSON response, if present.
        """
        # Creations only contribute to a collection already proven by a successful read.
        is_creation = method == "POST" and status == HTTPStatus.CREATED and record_id is not None
        if is_creation:
            record_digest = hashlib.sha256(record_id.encode()).digest()
            destinations = self.collection_ids if collection in self.collection_ids else self._pending_creations
            destinations.setdefault(collection, set()).add(record_digest)
            return

        # Preserve proofs from child lists even when their containing record has not been masked yet.
        is_json_read = method == "GET" and "json" in media_type
        if is_json_read:
            observed_ids = collection_record_ids(body)
            if observed_ids:
                known_ids = self.collection_ids.setdefault(collection, set())
                known_ids.update(observed_ids)
                known_ids.update(self._pending_creations.pop(collection, ()))

    def _record_shapes(self, endpoint: _RouteSamples, sample: SampleStructure, include_body: bool, binary: bool, missing_body: bool) -> None:
        """Combine request fields and any observed response with earlier endpoint samples.

        Args:
            endpoint: Route evidence to update in place.
            sample: Value-free request and response structure, with status zero for incomplete reads.
            include_body: Whether the request has a modeled non-operation body.
            binary: Whether to describe the response as a download.
            missing_body: Whether the response lacked a parsed body.
        """
        # Keep all query names even for incomplete responses.
        known_fields = set(endpoint["queryParameters"])
        combined_fields = known_fields.union(sample.query_names)
        endpoint["queryParameters"] = sorted(combined_fields)
        if include_body:
            request_variants = endpoint.get("requestSchema")
            if request_variants is None:
                request_variants = endpoint["requestSchema"] = ShapeVariants()
            request_variants.add(sample.request_shape)

        # Downloads and unparsed text have a known representation without inspecting their values.
        if not sample.status:
            return
        schema = sample.response_shape
        unparsed_text = missing_body and sample.media_type.startswith("text/")
        if binary:
            schema = {"type": "string", "format": "binary"}
        elif unparsed_text:
            schema = {"type": "string"}
        status = str(sample.status)
        variants = self._response_bucket(endpoint, status, sample.media_type)
        variants.add(schema)

    @staticmethod
    def _response_bucket(endpoint: _RouteSamples, status: str, media_type: str) -> ShapeVariants:
        """Return the mutable shape index for a response, creating it when absent.

        Args:
            endpoint: Route observations to update in place.
            status: Completed HTTP status as an OpenAPI response key.
            media_type: Normalized response media type.
        """
        responses = endpoint["responses"]
        if status not in responses:
            responses[status] = {"description": "Observed response; inferred from samples.", "content": {}}

        # Keep separate indexes for media types within the same HTTP status.
        content = responses[status]["content"]
        variants = content.get(media_type)
        if variants is None:
            variants = content[media_type] = ShapeVariants()
        return variants

    def _record_response_definition(self, url, content_type, parsed_body, raw_text):
        """Inspect successful parsed documents or bounded GraphQL schema text for definitions."""
        if isinstance(parsed_body, dict):
            self._definition(parsed_body, url)
            return
        if parsed_body is not None or not isinstance(raw_text, str):
            return

        has_graphql_suffix = urlsplit(url).path.endswith((".graphql", ".gql"))
        if "graphql" not in content_type and not has_graphql_suffix:
            return
        if len(raw_text.encode()) > MAX_CAPTURE_BODY_BYTES:
            return

        try:
            schema = graphql_schema(raw_text)
            self.record_definition("graphql-schema", schema, url)
        except BrowserError:
            self.failures += 1

    def record_definition(self, kind, text, location=None):
        """Deduplicate normalized definition text by kind/hash and retain its source locations."""
        key = (kind, hashlib.sha256(text.encode()).hexdigest())
        self.definitions[key] = text
        if location:
            self.definition_sources.setdefault(key, set()).add(location)

    def _definition(self, body, location=None):
        """Recognize and validate OpenAPI or GraphQL introspection objects, counting invalid definitions."""
        try:
            if "openapi" in body:
                value = openapi_document(body)
                kind, text = "openapi", json.dumps(value, indent=2) + "\n"
            elif "__schema" in body or isinstance(body.get("data"), dict) and "__schema" in body["data"]:
                kind, text = "graphql-schema", graphql_schema(body)
            else:
                return
            self.record_definition(kind, text, location)
        except BrowserError:
            self.failures += 1

    def har_text(self) -> str:
        """Return sanitized HAR JSON after resolving routes, approval pairs and downloads in place."""
        # Publish operation metadata before projecting the endpoint report.
        self._approvals.publish(self.documents, self.document_sources)
        self._downloads.publish()
        self._routes_dirty = True
        self._resolve_routes()
        return (
            json.dumps(
                {
                    "log": {
                        "version": "1.2",
                        "creator": {
                            "name": "browser-sourced-api-client-generator",
                            "version": "0.1.0",
                        },
                        "entries": self.entries,
                        "_sanitized": True,
                    }
                },
                indent=2,
            )
            + "\n"
        )

    def record_script_hints(self, source: str, url: str, location: str) -> None:
        """Record masked fetch hints and a source path proof without keeping script or raw URL values.

        Args:
            source: Bounded JavaScript text to inspect without execution.
            url: Observed URL before masking, used only to calculate path proof.
            location: Already sanitized location used if the URL cannot be indexed.
        """
        # Standalone script observations can use ancestor evidence without creating a captured route.
        observed = None
        try:
            parsed = urlsplit(url)
            request_url = parsed._replace(fragment="").geturl()
            origin, path, _parameters = route(request_url)
            key = RouteKey(origin, path, "GET", "")
            proof = _path_proof(request_url, origin)
            observed = _ObservedRoute(key, proof)
        except (ValueError, BrowserError):
            pass
        references = unresolved_urls(source, location)
        if references:
            self._script_hints.setdefault(observed, set()).update(references)

    @property
    def unresolved_urls(self) -> set[ScriptReference]:
        """Return script references whose source URLs use all proven ancestor masks."""
        result = set()
        for observed, hints in self._script_hints.items():
            if observed is None:
                result.update(hints)
                continue
            route = self._proven_route(observed)
            location = route.origin + route.path
            updated_hints = (hint._replace(source=location) for hint in hints)
            result.update(updated_hints)
        return result

    @property
    def endpoints(self) -> dict[RouteKey, dict[str, Any]]:
        """Return endpoint observations grouped by their latest proven route templates."""
        self._resolve_routes()
        return self._resolved_endpoints

    @property
    def exchange_ids(self) -> dict[RouteKey, set[str]]:
        """Return distinct exchange IDs grouped by their latest proven route templates."""
        self._resolve_routes()
        return self._resolved_exchange_ids

    def _resolve_routes(self) -> None:
        """Project captured routes and exchange IDs from all available collection evidence."""
        if not self._routes_dirty:
            return

        # Keep the original observations separate so later exports can apply newly learned masks.
        projected: dict[RouteKey, list[_ObservedSamples]] = {}
        identities: dict[RouteKey, set[str]] = {}
        for observed, samples in self._observed_routes.items():
            route = self._proven_route(observed)
            ids = samples.exchange_ids
            if route != observed.route:
                ids = self._rewrite_route_entries(route, samples.requests)
            identities.setdefault(route, set()).update(ids)
            projected.setdefault(route, []).append(samples)

        # Combine shapes only in the exported view, where the final templates are known.
        endpoints = {}
        for route, samples in projected.items():
            observations = len(identities[route])
            endpoints[route] = self._resolved_samples(route, samples, observations)
        self._resolved_endpoints = endpoints
        self._resolved_exchange_ids = identities
        self._routes_dirty = False

    def _proven_route(self, observed: _ObservedRoute) -> RouteKey:
        """Return a route whose collection segments are masked.

        Args:
            observed: Original sanitized route and optional concrete path digests for a REST request.
        """
        if observed.proof is None or not observed.proof.segments:
            return observed.route
        segments = observed.route.path.split("/")
        terminal_index = observed.proof.segments[-1].index
        terminal_confirmed = observed.proof.collection in self._confirmed_rest_paths

        # Mask proven ancestors independently, but require response proof for the final identifier.
        for proof in observed.proof.segments:
            eligible = proof.index != terminal_index or terminal_confirmed
            known_ids = self.collection_ids.get(proof.collection, ())
            if eligible and proof.record_digest in known_ids:
                segments[proof.index] = f"{{id_{proof.index}}}"
        path = "/".join(segments)
        return observed.route._replace(path=path)

    def _rewrite_route_entries(self, route: RouteKey, requests: list[_TrackedRequest]) -> set[str]:
        """Update saved request paths and return their distinct exchange IDs under the proven template.

        Args:
            route: Parameterized request route used to rewrite all entries.
            requests: Retained HAR requests from the same original route and concrete path.
        """
        encoded_path = quote(route.path, safe="/%-._~")
        identities = set()
        for tracked in requests:
            # Preserve the sanitized query and replay IDs while replacing the path.
            entry = self.entries[tracked.index]
            request = entry["request"]
            address = urlsplit(request["url"])
            masked_address = address._replace(path=encoded_path)
            request["url"] = masked_address.geturl()
            observation_id = exchange_id(route, tracked.fingerprint)
            entry["_exchangeId"] = observation_id
            identities.add(observation_id)
        return identities

    def _resolved_samples(
        self, route: RouteKey, samples: list[_ObservedSamples], observations: int, *, masked_segment_pattern: re.Pattern[str] = MASKED_PATH_SEGMENT
    ) -> dict[str, Any]:
        """Return one endpoint report without changing the source samples.

        Args:
            route: Final route after applying current collection evidence.
            samples: One or more original sample buckets that now share the route.
            observations: Number of distinct exchange IDs for the route.
            masked_segment_pattern: Pattern for the generated path parameters, default MASKED_PATH_SEGMENT.
        """
        first, *remaining = samples
        # Copy indexes only when merging multiple original buckets can mutate them.
        endpoint = deepcopy(first.endpoint) if remaining else dict(first.endpoint)
        segments = route.path.split("/")
        path_parameters = [segment[1:-1] for segment in segments if masked_segment_pattern.fullmatch(segment)]
        endpoint.update(path=route.path, pathParameters=path_parameters, observations=observations)
        for original in remaining:
            self._merge_request_samples(endpoint, original.endpoint)
            responses = self._response_variants(original.endpoint)
            for response in responses:
                variants = self._response_bucket(endpoint, response.status, response.media_type)
                variants.merge(response.variants)
        return endpoint

    @staticmethod
    def _merge_request_samples(target: _RouteSamples, original: _RouteSamples) -> None:
        """Combine query names and body shapes while preserving warnings about unsupported bodies.

        Args:
            target: Observations for the parameterized route to update.
            original: Earlier observations for the concrete path.
        """
        # Keep query names independent of request body support.
        known_fields = set(target["queryParameters"])
        combined_fields = known_fields.union(original["queryParameters"])
        target["queryParameters"] = sorted(combined_fields)
        if original.get("requestBodyUnmodeled"):
            target["requestBodyUnmodeled"] = True
        if "requestSchema" in original:
            original_variants = original["requestSchema"]
            target_variants = target.get("requestSchema")
            if target_variants is None:
                target_variants = target["requestSchema"] = ShapeVariants()
            target_variants.merge(original_variants)

    @staticmethod
    def _response_variants(endpoint: _RouteSamples) -> Iterator[_ResponseVariants]:
        """Yield each shape index with its HTTP status and media type, skipping incomplete reads.

        Args:
            endpoint: Samples for a path that now belongs to a shared template.
        """
        # Traverse the OpenAPI hierarchy once, without copying the schemas.
        responses = endpoint["responses"].items()
        for status, response in responses:
            media_types = response["content"].items()
            for media_type, media in media_types:
                yield _ResponseVariants(status, media_type, media)

    def files(self, source: str, *, sign_in_url: str | None = None, endpoint_id_hex_characters: int = ENDPOINT_ID_HEX_CHARACTERS) -> dict[str, str]:
        """Assemble sanitized HAR, inferred REST schemas, real definitions and coverage reporting.

        Resolve late collection evidence in place before building the report.
        Keep GraphQL documents individually and combine them only when named definitions
        do not conflict. Inferred shapes describe the traffic observed during capture.

        Args:
            source: Capture source recorded in the report, such as browser or har.
            sign_in_url: Optional browser starting URL saved for later interactive sign-in, default None.
                The observed requests supply the API endpoints.
            endpoint_id_hex_characters: Number of hexadecimal characters in a generated endpoint ID, default 12.
        """
        # Finalize routes before enumerating endpoints so both exports use identical paths.
        captured_har = self.har_text()
        ordered_routes = sorted(self.endpoints)
        indexed_endpoints = (self.endpoints[route_key] for route_key in ordered_routes)
        endpoints = [self._export_endpoint(endpoint) for endpoint in indexed_endpoints]
        groups = {}
        for endpoint in endpoints:
            if endpoint["graphql"] or endpoint.get("graphqlUnmodeled"):
                continue
            spec = groups.setdefault(
                endpoint["origin"],
                {
                    "openapi": "3.1.0",
                    "info": {"title": "Observed API", "version": "0.0.0"},
                    "servers": [{"url": endpoint["origin"]}],
                    "paths": {},
                    "x-discovery-inferred": True,
                    "x-discovery-limitations": "Observed traffic only. Shapes are inferred, required fields and completeness are unknown.",
                },
            )
            digest = hashlib.sha256((endpoint["method"] + endpoint["path"]).encode()).hexdigest()[:endpoint_id_hex_characters]
            parameters = [{"name": key, "in": "path", "required": True, "schema": {"type": "string"}} for key in endpoint["pathParameters"]]
            parameters += [{"name": key, "in": "query", "required": False, "schema": {"type": "string"}} for key in endpoint["queryParameters"]]
            item = {
                "operationId": endpoint["method"].lower() + "_" + digest,
                "parameters": parameters,
                "responses": endpoint["responses"] or {"default": {"description": "No completed response observed."}},
                "x-discovery-inferred": True,
            }
            if endpoint.get("requestBodyUnmodeled"):
                item["x-discovery-request-body-unmodeled"] = True
            if "requestSchema" in endpoint:
                item["requestBody"] = {"required": False, "content": {"application/json": {"schema": endpoint["requestSchema"]}}}
            spec["paths"].setdefault(endpoint["path"], {})[endpoint["method"].lower()] = item
        files = {"capture.har": captured_har}
        for index, spec in enumerate(groups.values(), 1):
            openapi_document(spec)
            files[f"openapi-inferred-{index:04}.json"] = json.dumps(spec, indent=2, sort_keys=True) + "\n"
        for index, ((kind, _digest), text) in enumerate(self.definitions.items(), 1):
            files[f"{kind}-downloaded-{index:04}." + ("json" if kind == "openapi" else "graphql")] = text
        conflicts = set()
        combined = {}
        if self.documents:
            # A document may contain multiple operations and shared fragments.
            # Preserve distinct documents separately to avoid duplicate definitions.
            for index, text in enumerate(self.documents.values(), 1):
                files[f"operations-{index:04}.graphql"] = text
                for definition in parse(text).definitions:
                    key = (definition.kind, definition.name.value)
                    if key in combined and print_ast(combined[key]) != print_ast(definition):
                        conflicts.add(definition.name.value)
                    combined[key] = definition
            if not conflicts:
                files["operations.graphql"] = print_ast(DocumentNode(definitions=tuple(combined.values()))) + "\n"
        # A sanitized replay can keep its exchange ID under a different route classification.
        exchange_ids_by_route = self.exchange_ids.values()
        distinct_exchange_ids: set[str] = set().union(*exchange_ids_by_route)

        # Report script hints separately from confirmed traffic.
        ordered_references = sorted(self.unresolved_urls)
        script_references = [reference._asdict() for reference in ordered_references]
        files["discovery.json"] = (
            json.dumps(
                {
                    "source": source,
                    **({"website": urlsplit(sign_in_url)._replace(query="").geturl()} if sign_in_url else {}),
                    "observations": len(distinct_exchange_ids),
                    "unresolvedUrls": script_references,
                    "harEntries": len(self.entries),
                    "omitted": self.omitted,
                    "definitionFailures": self.failures,
                    "bounded": self.omitted > 0,
                    "captureFailures": self.capture_failures,
                    "graphqlDefinitionConflicts": sorted(conflicts),
                    "endpoints": endpoints,
                    "definitionFiles": sorted(name for name in files if name != "capture.har"),
                    "liveVerified": False,
                    "completeServiceCoverage": False,
                    "limitations": [
                        "Only observed traffic is represented.",
                        "HAR values and headers are redacted.",
                        "GraphQL operations are not a complete schema.",
                        "OpenAPI marked inferred requires review before use.",
                    ],
                },
                indent=2,
            )
            + "\n"
        )
        return files

    @staticmethod
    def _export_endpoint(endpoint: Mapping[str, Any]) -> dict[str, Any]:
        """Render indexed shapes as JSON-ready schemas without changing the indexes.

        Args:
            endpoint: Internal route with shape indexes and report metadata.
        """
        # The report and inferred contract use the same rendered schemas.
        exported = dict(endpoint)
        responses = {}
        for status, response in endpoint["responses"].items():
            media_types = response["content"].items()
            schemas = {media_type: {"schema": variants.export()} for media_type, variants in media_types}
            responses[status] = {"description": response["description"], "content": schemas}
        exported["responses"] = responses

        request_variants = endpoint.get("requestSchema")
        if request_variants is not None:
            exported["requestSchema"] = request_variants.export()
        return exported


def _confirms_terminal(proof: _PathProof, binary_response: bool, record_id: str | None) -> bool:
    """Return whether a successful response can confirm the final path segment.

    Args:
        proof: Digests for the concrete request path before redaction.
        binary_response: Whether the response is a binary download.
        record_id: Scalar ID returned by the detail as JSON, if present.
    """
    if not proof.segments:
        return False
    if binary_response:
        return True
    if record_id is None:
        return False
    record_digest = hashlib.sha256(record_id.encode()).digest()
    return proof.segments[-1].record_digest == record_digest


def import_har(path, max_entries=DEFAULT_MAX_ENTRIES):
    """Load a size-bounded HAR and pass each exchange through the discovery sanitizer."""
    try:
        from .discovery_manifest import read_text

        document = json.loads(read_text(path, MAX_HAR_BYTES))
        entries = document["log"]["entries"]
        if not isinstance(entries, list):
            raise ValueError()
    except Exception:
        raise BrowserError("Supply a valid HAR file no larger than 32 MiB.") from None
    discovery = Discovery(max_entries)
    for entry in entries:
        discovery.add(entry)
    return discovery


def new_output(path):
    """Resolve an unused output path whose parent exists, without creating any files."""
    path = Path(path).expanduser().absolute()
    if os.path.lexists(path):
        raise BrowserError("Output already exists. Choose a new directory.")
    if not path.parent.is_dir():
        raise BrowserError("The output parent directory must already exist.")
    return path


def publish(path, files):
    """Create a private output directory and exclusive files without overwriting existing paths.

    On a write failure leave partial output available for inspection and report a bounded
    error rather than silently removing evidence.
    """
    path = new_output(path)
    path.mkdir(mode=0o700)
    try:
        for name, text in files.items():
            if Path(name).name != name:
                raise BrowserError("Invalid output filename.")
            descriptor = os.open(path / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(text)
    except Exception:
        raise BrowserError("Output could not be completed. Inspect the new directory before retrying; existing output was not overwritten.") from None
