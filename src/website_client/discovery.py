"""Turn browser observations or HAR entries into bounded, sanitized definitions."""

import base64
import hashlib
import json
import math
import os
import re
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from http import HTTPStatus
from http.client import HTTPS_PORT
from pathlib import Path
from typing import Any, NamedTuple, NotRequired, TypedDict
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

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
    collection_ids: Mapping[tuple[str, str], set[bytes]] | None = None,
    response_record_id: str | None = None,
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
        collection_ids: Record ID digests by origin and collection path, default None.
        response_record_id: Optional JSON record ID, default None. When supplied, collection
            matching also requires it to equal the final request path segment.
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
    last_segment_index = parsed.path.rstrip("/").count("/")
    for index, raw in enumerate(parsed.path.split("/")):
        segment = unquote(raw)
        known_ids = collection_ids.get((base, "/".join(segments))) if collection_ids else None
        collection_record = known_ids and hashlib.sha256(segment.encode()).digest() in known_ids
        if response_record_id is not None:
            collection_record = collection_record and index == last_segment_index and segment == response_record_id
        # Keep placeholders from previously sanitized HAR entries as they are.
        existing_parameter = masked_segment_pattern.fullmatch(segment) is not None
        if existing_parameter:
            segments.append(segment)
            parameters.append(segment[1:-1])
            continue

        looks_like_identifier = segment.isdigit() or uuid_pattern.match(segment) is not None or hex_record_id.fullmatch(segment) is not None
        needs_masking = looks_like_identifier or len(segment) >= min_anonymized_characters or "@" in segment or collection_record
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


class _TrackedRead(NamedTuple):
    """Locate a retained HAR entry and its route-independent sample digest."""

    index: int
    fingerprint: str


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
        self.exchange_ids: dict[RouteKey, set[str]] = {}
        self.unresolved_urls: set[ScriptReference] = set()
        self.endpoints = {}
        self.documents = {}
        self.definitions = {}
        self.definition_sources = {}
        self.document_sources = {}
        self.document_declarations = {}
        self.graphql_endpoints = set()
        # Creation alone cannot prove a collection. Keep unconfirmed digests separate.
        self.collection_ids = {}
        self._pending_creations: dict[tuple[str, str], set[bytes]] = {}
        self._binary_by_candidate: dict[RouteKey, bool] = {}
        self._route_entries: dict[RouteKey, list[_TrackedRead]] = {}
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
            initial_path = path
            collection_key = (base, path.rstrip("/") or "/")
            is_rest_exchange = not graphql and not graphql_unknown
            # Promote creation digests only after an independent read proves the collection.
            created_record = is_rest_exchange and method == "POST" and status == HTTPStatus.CREATED and response_record_id is not None
            if created_record:
                record_digest = hashlib.sha256(response_record_id.encode()).digest()
                if collection_key in self.collection_ids:
                    self.collection_ids[collection_key].add(record_digest)
                else:
                    self._pending_creations.setdefault(collection_key, set()).add(record_digest)

            is_rest_read = is_rest_exchange and method == "GET"
            successful = HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES
            successful_rest_read = is_rest_read and successful
            if successful_rest_read:
                if binary_response:
                    base, path, path_params = route(request["url"], self.collection_ids)
                elif "json" in response_mime:
                    if response_record_id is not None:
                        base, path, path_params = route(request["url"], self.collection_ids, response_record_id=response_record_id)
                    observed_ids = collection_record_ids(body)
                    if observed_ids:
                        proven_key = (base, path.rstrip("/") or "/")
                        known_ids = self.collection_ids.setdefault(proven_key, set())
                        known_ids.update(observed_ids)
                        known_ids.update(self._pending_creations.pop(proven_key, ()))

            # Group evidence by origin and operation even when two paths match.
            operation_name = graphql["name"] if graphql else ""
            if graphql_unknown:
                endpoint_key = RouteKey.unmodeled(base, path, method)
            else:
                endpoint_key = RouteKey(base, path, method, operation_name)
            endpoint = self.endpoints.setdefault(
                endpoint_key,
                {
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
                },
            )
            if post.get("text") and payload is None:
                endpoint["requestBodyUnmodeled"] = True
            # Count the raw structure before converting text and binary responses to OpenAPI types.
            request_shape = shape(payload)
            response_shape = shape(body)
            sample = SampleStructure(query_names, request_shape, status, response_mime, response_shape)
            fingerprint = sample_fingerprint(entry, sample, started_at)
            observation_id = self._record_exchange(endpoint_key, fingerprint)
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
            # Index only retained reads so a late collection can rewrite every matching entry.
            if is_rest_read:
                self._track_read(endpoint_key, fingerprint, initial_path, successful, binary_response, response_record_id)
            if graphql and graphql["document"]:
                self._approvals.observe(graphql, payload, body, status, base + path, request["url"], endpoint, safe_request)
            self._downloads.observe(graphql, payload, body, status, request["url"], method, response_mime, endpoint, response.get("headers", []))
            # Script hints do not count as observed operations.
            if successful:
                readable_script = "javascript" in response_mime and isinstance(raw, str)
                within_budget = readable_script and len(raw.encode()) <= max_script_bytes
                if within_budget:
                    script_location = base + path
                    references = unresolved_urls(raw, script_location)
                    self.unresolved_urls.update(references)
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

    def _record_exchange(self, route_key: RouteKey, fingerprint: str) -> str:
        """Update the route count and return the stable ID to save in the HAR.

        Args:
            route_key: Registered endpoint for this sample.
            fingerprint: Value-free digest or saved identity from a sanitized HAR.
        """
        # Repeated copies share a count but still need an ID on every HAR entry.
        observation_id = exchange_id(route_key, fingerprint)
        route_ids = self.exchange_ids.setdefault(route_key, set())
        route_ids.add(observation_id)
        self.endpoints[route_key]["observations"] = len(route_ids)
        return observation_id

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

    def _track_read(
        self,
        endpoint: RouteKey,
        fingerprint: str,
        initial_path: str,
        successful: bool,
        binary_response: bool,
        response_record_id: str | None,
    ) -> None:
        """Index the latest HAR read so a later collection can anonymize all reads of that path.

        Only a successful binary read or matching record ID can establish a candidate.
        Failed reads still need rewriting when a successful read proves the route.

        Args:
            endpoint: Origin, current route, method and operation name.
            fingerprint: Value-free sample digest or saved exchange ID for this entry.
            initial_path: Path before applying identifiers learned from collections.
            successful: Whether this request received a 2xx response.
            binary_response: Whether the response is a binary download.
            response_record_id: ID from a JSON object, or None if absent.
        """
        # Failed reads must follow a successful read when its route is masked.
        entry_index = len(self.entries) - 1
        route_entries = self._route_entries.setdefault(endpoint, [])
        route_entries.append(_TrackedRead(entry_index, fingerprint))
        if not successful:
            return

        # A JSON detail response must confirm the final path segment.
        unmatched_detail = not binary_response and response_record_id != _last_path_segment(initial_path)
        if unmatched_detail:
            return
        candidate = endpoint._replace(path=initial_path)
        previously_binary = self._binary_by_candidate.get(candidate, False)
        self._binary_by_candidate[candidate] = previously_binary or binary_response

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
        # Capture the resolved evidence before serializing the saved entries.
        self._resolve_routes()
        self._approvals.publish(self.documents, self.document_sources)
        self._downloads.publish()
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

    def _resolve_routes(self) -> None:
        """Recheck saved reads against collection IDs and rewrite only newly proven routes."""
        # Ignore candidates already rewritten by an earlier export.
        pending_routes = (route_key for route_key in self._binary_by_candidate if route_key in self._route_entries)
        for original_route in pending_routes:
            has_binary_response = self._binary_by_candidate[original_route]
            path = original_route.path
            record_id = None if has_binary_response else _last_path_segment(path)
            observed_url = original_route.origin + path
            _, template, parameters = route(observed_url, self.collection_ids, record_id)
            if template == path:
                continue

            # Move both the saved entries and their inferred shapes together.
            resolved_route = original_route._replace(path=template)
            self._rewrite_route_entries(original_route, resolved_route)
            self._merge_route_samples(original_route, resolved_route, parameters)

    def _rewrite_route_entries(self, original_route: RouteKey, resolved_route: RouteKey) -> None:
        """Replace concrete HAR paths and recount distinct exchanges under the resolved route.

        Args:
            original_route: Indexed route whose entries still contain a record identifier.
            resolved_route: Same request with a parameterized path.
        """
        # Encode the route once for every matching entry.
        encoded_path = quote(resolved_route.path, safe="/%-._~")
        resolved_ids = self.exchange_ids.setdefault(resolved_route, set())
        saved_entries = self._route_entries.pop(original_route)
        for read in saved_entries:
            # Preserve the sanitized query while replacing the concrete path.
            entry = self.entries[read.index]
            request = entry["request"]
            address = urlsplit(request["url"])
            masked_address = address._replace(path=encoded_path)
            request["url"] = masked_address.geturl()

            # Deduplicate again under the proven route.
            observation_id = exchange_id(resolved_route, read.fingerprint)
            entry["_exchangeId"] = observation_id
            resolved_ids.add(observation_id)
        self.exchange_ids.pop(original_route)

    def _merge_route_samples(self, original_route: RouteKey, resolved_route: RouteKey, parameters: list[str]) -> None:
        """Move samples to a proven route and combine them with any earlier observations there.

        Args:
            original_route: Route whose HAR entries have just been rewritten.
            resolved_route: Parameterized route with the updated exchange IDs.
            parameters: Path parameter names in route order.
        """
        # Reuse the original endpoint when no other sample has established the template.
        original = self.endpoints.pop(original_route)
        original.update(path=resolved_route.path, pathParameters=parameters)
        target = self.endpoints.setdefault(resolved_route, original)
        target["observations"] = len(self.exchange_ids[resolved_route])
        if target is original:
            return

        # Fold earlier samples into the existing template without replacing alternatives.
        self._merge_request_samples(target, original)
        responses = self._response_variants(original)
        for response in responses:
            variants = self._response_bucket(target, response.status, response.media_type)
            variants.merge(response.variants)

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
                target["requestSchema"] = original_variants
            else:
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
        # Report script hints separately from confirmed traffic.
        observation_counts = (endpoint["observations"] for endpoint in endpoints)
        ordered_references = sorted(self.unresolved_urls)
        script_references = [reference._asdict() for reference in ordered_references]
        files["discovery.json"] = (
            json.dumps(
                {
                    "source": source,
                    **({"website": urlsplit(sign_in_url)._replace(query="").geturl()} if sign_in_url else {}),
                    "observations": sum(observation_counts),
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


def _last_path_segment(path: str) -> str:
    """Return the decoded terminal segment, or an empty string for the root path.

    Args:
        path: Request path before applying collection identifiers.
    """
    trimmed_path = path.rstrip("/")
    _, _, segment = trimmed_path.rpartition("/")
    return unquote(segment)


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
