"""Build the portable handoff from discovery's evidence and exported files."""

import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import replace
from itertools import chain
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import unquote, unquote_to_bytes, urljoin, urlsplit

from .browser import BrowserError, origin
from .definitions import graphql_schema, openapi_document
from .discovery_manifest import observed_endpoint, sha256
from .discovery_manifest.records import Artifact, Confidence, Exchange, Kind, Manifest, Protocol, Service, Source
from .source_evidence import MASKED_PATH_SEGMENT, RouteKey

if TYPE_CHECKING:
    from .discovery import Discovery

PathTemplate = tuple[tuple[bytes, ...], ...]


OpenAPIPaths = Mapping[str, Collection[str]]
PathsByEndpoint = Mapping[str, OpenAPIPaths]
OPENAPI_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})


class _ServerAddress(NamedTuple):
    """Identify a server before replacing private path segments in the exported URL."""

    origin: tuple[str, int]
    prefix: tuple[bytes, ...]


class _ServerBinding(NamedTuple):
    """Keep a published endpoint and the original address used to check ownership."""

    endpoint: str
    address: _ServerAddress
    prefix_is_visible: bool


def locations(values: Iterable[str]) -> list[str]:
    """Return sorted, unique endpoint locations, dropping unusable observations.

    Args:
        values: Observed request or definition URLs. An empty input returns an
            empty list.
    """
    result = []
    for value in values:
        try:
            result.append(observed_endpoint(value))
        except (BrowserError, ValueError):
            continue
    return sorted(set(result))


def capture_manifest(discovery: "Discovery", files: Mapping[str, str]) -> Manifest:
    """Build artifact provenance and service choices from captured definitions and operations.

    Published OpenAPI servers determine addresses; unresolved definitions remain unbound.
    GraphQL schemas and operations attach only to their observed endpoint locations.
    Services receive exchange IDs only when the files include the matching sanitized HAR.

    Args:
        discovery: Observed endpoints and source locations for the exported evidence.
        files: Sanitized capture documents keyed by their exported filenames.

    Returns:
        A validated discovery manifest. Stored documents keep their source
        details and may be referenced by a service or left unassigned.
    """
    artifacts: dict[str, Artifact] = {}
    targets: dict[str, Service] = {}
    paths_by_artifact: dict[str, PathsByEndpoint] = {}
    gql_endpoints = locations(discovery.graphql_endpoints)
    gql_schemas, operations = [], []
    for name, content in files.items():
        source, sources, declarations = Source.REPORT, [], []
        if name.startswith("openapi-"):
            kind = Kind.OPENAPI
            spec = openapi_document(content)
            inferred = bool(spec.get("x-discovery-inferred"))
            source = Source.INFERRED if inferred else Source.DOWNLOADED
            canonical = json.dumps(spec, indent=2) + "\n"
            definition_locations = discovery.definition_sources.get(("openapi", sha256(canonical)), ())
            sources = locations(definition_locations)
        elif name.startswith("graphql-schema-"):
            kind, source = Kind.GRAPHQL_SCHEMA, Source.DOWNLOADED
            sources = locations(discovery.definition_sources.get((kind.value, sha256(graphql_schema(content))), ()))
        elif name.startswith("operations") and name.endswith(".graphql"):
            kind = Kind.GRAPHQL_OPERATIONS
            key = sha256(content)
            if key not in discovery.document_sources and key not in discovery.document_declarations:
                key = sha256(content.rstrip("\n"))
            sources = locations(discovery.document_sources.get(key, ()))
            declarations = locations(discovery.document_declarations.get(key, ()))
            source = Source.CAPTURED if sources else Source.FRONTEND
        else:
            kind = Kind.HAR if name.endswith(".har") else Kind.REPORT
        item = Artifact.create(name, kind, content, source, locations=tuple(sources))
        if kind is Kind.GRAPHQL_OPERATIONS and declarations:
            item = replace(
                item,
                provenance=replace(
                    item.provenance,
                    locations=tuple(sorted(set(sources + declarations))),
                ),
            )
        artifacts[item.id] = item
        if kind is Kind.OPENAPI:
            # Keep publishing top-level servers. Apply narrower server overrides only to their evidence.
            # Resolve relative servers against the original URL before redacting provenance.
            bases = sorted(definition_locations) or [""]
            paths_by_endpoint = _declared_paths_by_endpoint(spec, bases)
            paths_by_artifact[item.id] = paths_by_endpoint
            for endpoint in paths_by_endpoint:
                target = Service.create(
                    Protocol.OPENAPI,
                    endpoint,
                    item.id,
                    confidence=Confidence.INFERRED if inferred else Confidence.PUBLISHED,
                )
                prior = targets.get(target.id)
                if prior and prior.schema_artifact != target.schema_artifact:
                    if prior.confidence is Confidence.INFERRED and not inferred:
                        targets[target.id] = target
                    elif not inferred and prior.confidence is not Confidence.INFERRED:
                        # Preserve both versions as explicit choices.
                        target = replace(target, id=target.id + "-" + item.sha256[:8])
                        targets[target.id] = target
                else:
                    targets[target.id] = target
        elif kind is Kind.GRAPHQL_SCHEMA:
            gql_schemas.append((item, sources))
        elif kind is Kind.GRAPHQL_OPERATIONS and name != "operations.graphql":
            operations.append((item, sources))
    for endpoint in gql_endpoints:
        schemas = [item for item, sources in gql_schemas if endpoint in sources]
        if not schemas:
            schemas = [None]
        for schema in schemas:
            bound = tuple(item.id for item, sources in operations if endpoint in sources)
            target = Service.create(
                Protocol.GRAPHQL,
                endpoint,
                schema.id if schema else None,
                bound,
                Confidence.PUBLISHED if schema else Confidence.OBSERVED,
            )
            if len(schemas) > 1:
                target = replace(target, id=target.id + "-" + schema.sha256[:8])
            targets[target.id] = target
    individual_ids = tuple(item.id for item, _sources in operations)
    for item in tuple(artifacts.values()):
        if item.name == "operations.graphql":
            artifacts[item.id] = replace(
                item,
                provenance=replace(item.provenance, derived_from=individual_ids),
            )
    services = _attach_exchanges(discovery, artifacts.values(), targets.values(), paths_by_artifact)
    return Manifest.create(tuple(artifacts.values()), services)


def _declared_paths_by_endpoint(
    spec: Mapping[str, Any], bases: Iterable[str], *, operation_methods: frozenset[str] = OPENAPI_METHODS
) -> dict[str, dict[str, set[str]]]:
    """Return path/method indexes keyed by published endpoint, or empty if no server resolves.

    Keep a published endpoint with an empty index when its literal prefix cannot be verified.

    Args:
        spec: Validated OpenAPI document with local references only.
        bases: Locations of the definition for resolving relative URLs, or one empty string.
        operation_methods: Supported OpenAPI operation keys, default OPENAPI_METHODS.
    """
    # Only document-level defaults establish services, even if every operation overrides them.
    definition_locations = tuple(bases)
    servers = spec.get("servers", [{"url": "/"}])
    defaults = _server_bindings(servers, definition_locations)
    by_endpoint: dict[str, dict[str, set[str]]] = {binding.endpoint: {} for binding in defaults}
    if not by_endpoint:
        return by_endpoint

    # An observed placeholder cannot prove a specific literal in the published server prefix.
    comparable_servers = tuple(binding for binding in defaults if binding.prefix_is_visible)
    paths = spec.get("paths", {})
    for path, item in paths.items():
        if not path.startswith("/"):
            continue
        fields = _path_item_fields(spec, item, operation_methods)
        path_servers = fields.get("servers")
        methods = fields.keys() & operation_methods
        for method in methods:
            operation = fields[method]
            overrides = operation.get("servers") or path_servers
            eligible_servers = _eligible_servers(comparable_servers, overrides, definition_locations)
            for binding in eligible_servers:
                path_methods = by_endpoint[binding.endpoint].setdefault(path, set())
                path_methods.add(method)
    return by_endpoint


def _path_item_fields(spec: Mapping[str, Any], item: Mapping[str, Any], methods: Collection[str]) -> dict[str, Any]:
    """Collect operations and servers from a local Path Item chain or return empty if they conflict.

    Args:
        spec: Document root used to resolve local JSON Pointers.
        item: Path Item with inline operations or a local reference.
        methods: HTTP method keys to keep alongside the path-level server list.
    """
    # A local Path Item can add fields inline. Conflicts do not establish server ownership.
    relevant_fields = set(methods) | {"servers"}
    fields: dict[str, Any] = {}
    visited = set()
    while item:
        recognized = item.keys() & relevant_fields
        for key in recognized:
            value = item[key]
            conflicting = key in fields and fields[key] != value
            if conflicting:
                return {}
            fields[key] = value

        reference = item.get("$ref")
        has_unseen_reference = reference and reference not in visited
        if not has_unseen_reference:
            break
        visited.add(reference)
        item = _local_path_item(spec, reference) or {}
    return fields


def _eligible_servers(defaults: tuple[_ServerBinding, ...], overrides: list[dict[str, Any]] | None, bases: tuple[str, ...]) -> Iterable[_ServerBinding]:
    """Return top-level bindings present in the effective server list.

    Args:
        defaults: Resolved top-level server bindings that can own evidence.
        overrides: Nearest nonempty operation or path server list, or None to inherit.
        bases: Locations used to resolve relative server URLs.
    """
    if not overrides:
        return defaults
    override_bindings = _server_bindings(overrides, bases)
    effective_addresses = {binding.address for binding in override_bindings}
    return (binding for binding in defaults if binding.address in effective_addresses)


def _server_bindings(servers: Iterable[Mapping[str, Any]], bases: tuple[str, ...]) -> tuple[_ServerBinding, ...]:
    """Return unique resolved bindings in declaration order, or empty if none resolve.

    Args:
        servers: Server declarations from one OpenAPI level.
        bases: Definition locations or one empty string if the source location is unavailable.
    """
    bindings = {}
    for server in servers:
        for base in bases:
            try:
                url = urljoin(base, server["url"])
                binding = _server_binding(url)
            except (BrowserError, KeyError, ValueError):
                continue
            bindings[binding] = None
    return tuple(bindings)


def _server_binding(url: str, *, masked_segment_pattern: re.Pattern[str] = MASKED_PATH_SEGMENT) -> _ServerBinding:
    """Return the exported endpoint and original origin and prefix used to compare ownership.

    Invalid or unsupported URLs raise BrowserError or ValueError.

    Args:
        url: Absolute authored server URL, with any relative path already resolved.
        masked_segment_pattern: Pattern for hidden path segments, default MASKED_PATH_SEGMENT.
    """
    endpoint = observed_endpoint(url)
    parsed = urlsplit(url)
    clean_url = parsed._replace(query="", fragment="").geturl()
    server_origin = origin(clean_url)
    encoded_segments = parsed.path.rstrip("/").split("/")
    segments = (unquote_to_bytes(segment) for segment in encoded_segments)
    address = _ServerAddress(origin=server_origin, prefix=tuple(segments))

    # Preserve the last distinction that disappears when different literals get the same mask.
    sanitized_prefix = urlsplit(endpoint).path.split("/")
    masked_segments = (masked_segment_pattern.fullmatch(segment) is not None for segment in sanitized_prefix)
    prefix_is_visible = not any(masked_segments)
    return _ServerBinding(endpoint=endpoint, address=address, prefix_is_visible=prefix_is_visible)


def _local_path_item(spec: Mapping[str, Any], reference: str) -> Mapping[str, Any] | None:
    """Read a bundled Path Item from the local document, or return None if unresolved.

    Args:
        spec: Validated OpenAPI document root.
        reference: Fragment JSON Pointer from a Path Item.
    """
    if not reference.startswith("#/"):
        return None

    # Decode the fragment before splitting the pointer, then unescape each token.
    pointer = unquote(reference[2:])
    tokens = pointer.split("/")
    item: object = spec
    for token in tokens:
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(item, Mapping):
            item = item.get(key)
        elif isinstance(item, list):
            item = _pointer_array_item(item, key)
        else:
            return None
    return item if isinstance(item, Mapping) else None


def _pointer_array_item(items: list[object], key: str) -> object:
    """Return a zero-based item or None when the pointer does not select an array element.

    Args:
        items: JSON array reached while resolving a local reference.
        key: Canonical decimal index token, with no leading zeros except for zero itself.
    """
    # Limit the token before conversion so oversized indexes do no unnecessary work.
    max_digits = len(str(len(items)))
    valid_index = len(key) <= max_digits and key.isascii() and key.isdecimal()
    if not valid_index:
        return None
    index = int(key)
    within_bounds = index < len(items)
    canonical_spelling = str(index) == key
    selects_array_item = within_bounds and canonical_spelling
    if not selects_array_item:
        return None
    return items[index]


def _attach_exchanges(
    discovery: "Discovery",
    artifacts: Iterable[Artifact],
    services: Iterable[Service],
    paths_by_artifact: Mapping[str, PathsByEndpoint],
) -> tuple[Service, ...]:
    """Return services with matching exchanges, leaving them unchanged without the captured HAR.

    Args:
        discovery: Captured endpoint observations and exchange IDs.
        artifacts: Documents available to reference by ID.
        services: Bound REST and GraphQL services.
        paths_by_artifact: OpenAPI paths and methods by definition ID and service endpoint.
    """
    # Only the exact saved HAR can substantiate every indexed exchange.
    captured_har = discovery.har_text()
    har_files = (document for document in artifacts if document.kind is Kind.HAR)
    matching_ids = (document.id for document in har_files if document.content == captured_har)
    ordered_ids = sorted(matching_ids)
    source_ids = tuple(ordered_ids)
    if not source_ids:
        return tuple(services)

    # Attach only the observations covered by each service definition.
    updated_services = (_with_exchanges(discovery, service, paths_by_artifact, source_ids) for service in services)
    return tuple(updated_services)


def _with_exchanges(
    discovery: "Discovery",
    service: Service,
    paths_by_artifact: Mapping[str, PathsByEndpoint],
    source_ids: tuple[str, ...],
) -> Service:
    """Return a service with its observed exchanges, including an empty inventory for no matches.

    Args:
        discovery: Capture with finalized endpoint identities.
        service: Bound service to copy.
        paths_by_artifact: OpenAPI paths and methods by definition ID and service endpoint, empty for GraphQL.
        source_ids: Sorted IDs of matching sanitized HAR files.
    """
    paths_by_endpoint = paths_by_artifact.get(service.schema_artifact or "", {})
    paths = paths_by_endpoint.get(service.endpoint, {})
    exchange_ids = _service_exchange_ids(discovery, service, paths)
    observations = (Exchange(exchange_id, source_ids) for exchange_id in exchange_ids)
    return replace(service, exchanges=tuple(observations))


def _service_exchange_ids(discovery: "Discovery", service: Service, paths: Mapping[str, Collection[str]]) -> list[str]:
    """Return sorted distinct exchange IDs, or an empty list if no observed route matches.

    Args:
        discovery: Captured endpoints and exchange IDs grouped by route.
        service: Service whose origin and protocol must match each observation.
        paths: Declared REST methods by route, empty for GraphQL.
    """
    # Match the origin and protocol before combining route inventories.
    matches = _evidence_matcher(service, paths)
    observed_routes = discovery.exchange_ids.items()
    ids_by_route = (ids for route, ids in observed_routes if matches(route))
    all_ids = chain.from_iterable(ids_by_route)
    unique_ids = set(all_ids)
    return sorted(unique_ids)


def _evidence_matcher(
    service: Service,
    paths: Mapping[str, Collection[str]],
) -> Callable[[RouteKey], bool]:
    """Build a route matcher for counting retained exchanges without granting website eligibility.

    Args:
        service: Canonical service endpoint and protocol.
        paths: Declared REST methods by path, empty for GraphQL.
    """
    service_url = urlsplit(service.endpoint)
    service_origin = origin(service.endpoint)
    service_path = service_url.path or "/"
    patterns = _rest_evidence_paths(service_path, paths)

    def matches(route: RouteKey) -> bool:
        """Check whether a trusted discovery route supplies evidence for this service.

        Args:
            route: Canonical origin, sanitized path, HTTP method and optional GraphQL operation name.
        """
        # A matching path must never cross hosts or nondefault ports.
        if origin(route.origin) != service_origin:
            return False
        is_graphql = bool(route.operation_name)
        if service.protocol is Protocol.GRAPHQL:
            return is_graphql and route.path == service_path
        if is_graphql:
            return False

        # Match a declared method and its full path, including any server prefix.
        method = route.method.lower()
        # Decode after splitting, so an encoded slash remains inside its own segment.
        encoded_segments = route.path.split("/")
        segments = [unquote_to_bytes(segment) for segment in encoded_segments]
        candidates = patterns.get((method, len(segments)), ())
        matching_paths = (_matches_template(segments, template) for template in candidates)
        return any(matching_paths)

    return matches


def _rest_evidence_paths(base_path: str, paths: Mapping[str, Collection[str]]) -> dict[tuple[str, int], list[PathTemplate]]:
    """Index declared templates by HTTP method and number of path segments.

    Args:
        base_path: Path component of the service endpoint.
        paths: OpenAPI paths and their declared method keys.

    Returns:
        Templates whose segments contain the literal text around each placeholder.
        A segment without placeholders has just one literal.
    """
    patterns: dict[tuple[str, int], list[PathTemplate]] = {}
    prefix = base_path.rstrip("/")
    for path, methods in paths.items():
        # Split on real slashes so no parameter can absorb an extra segment.
        full_path = prefix + path
        segments = full_path.split("/")
        segment_literals = (re.split(r"\{[^{}]+\}", segment) for segment in segments)
        template = tuple(_decode_literals(literals) for literals in segment_literals)
        segment_count = len(template)
        for method in methods:
            patterns.setdefault((method, segment_count), []).append(template)
    return patterns


def _decode_literals(literals: list[str]) -> tuple[bytes, ...]:
    """Normalize encoded path literals, preserving their byte values.

    Args:
        literals: Pieces of a template segment after removing its placeholders.
    """
    decoded = (unquote_to_bytes(literal) for literal in literals)
    return tuple(decoded)


def _matches_template(segments: list[bytes], template: PathTemplate) -> bool:
    """Return whether all corresponding segments match.

    Args:
        segments: Sanitized path split on slashes, with the same length as the template.
        template: Literal pieces for each declared path segment.
    """
    pairs = zip(segments, template, strict=True)
    matching_segments = (_matches_segment(segment, literals) for segment, literals in pairs)
    return all(matching_segments)


def _matches_segment(segment: bytes, literals: tuple[bytes, ...], *, masked_segment_pattern: re.Pattern[str] = MASKED_PATH_SEGMENT) -> bool:
    """Match literal boundaries and leave at least one character per placeholder.

    Args:
        segment: One sanitized path segment.
        literals: Nonempty collection of literal pieces between placeholders, including the prefix and suffix.
        masked_segment_pattern: Pattern for segments whose original text is unavailable, default MASKED_PATH_SEGMENT.
    """
    # The placeholder spelling cannot prove any literal text from the original path.
    observed_text = segment.decode("utf-8", errors="replace")
    is_masked = masked_segment_pattern.fullmatch(observed_text) is not None
    if is_masked:
        return literals == (b"", b"")
    if len(literals) == 1:
        return segment == literals[0]

    # Find the interior literals from left to right without regex backtracking.
    prefix, *interior, suffix = literals
    has_boundaries = segment.startswith(prefix) and segment.endswith(suffix)
    if not has_boundaries:
        return False
    position = len(prefix)
    suffix_start = len(segment) - len(suffix)
    for literal in interior:
        match = segment.find(literal, position + 1, suffix_start)
        if match < 0:
            return False
        position = match + len(literal)
    return position < suffix_start


def captured_website(manifest: Manifest, service: Service, *, openapi_paths: Mapping[str, Collection[str]] | tuple[()] = ()) -> str | None:
    """Return the sign-in address only from reports that observed the selected service.

    Args:
        manifest: Capture manifest containing discovery reports.
        service: Selected API service whose observed website is needed.
        openapi_paths: Declared paths indexed by path, with the HTTP methods under each path.
    """
    websites = []
    for document in manifest.artifacts:
        if document.kind is not Kind.REPORT or document.name != "discovery.json":
            continue
        try:
            report = json.loads(document.content)
        except Exception:
            continue
        if not isinstance(report, dict) or report.get("source") != "browser":
            continue
        endpoints = report.get("endpoints")
        if not isinstance(endpoints, list) or not any(observed_service(endpoint, service, openapi_paths) for endpoint in endpoints):
            continue
        website = report.get("website")
        if not isinstance(website, str):
            return None
        try:
            origin(website)
        except BrowserError:
            return None
        websites.append(urlsplit(website)._replace(query="").geturl())
    if not websites or any(value != websites[0] for value in websites):
        return None
    return websites[0]


def observed_service(endpoint: object, service: Service, openapi_paths: Mapping[str, Collection[str]] | tuple[()]) -> bool:
    """Match a captured request against the selected API address and protocol.

    Args:
        endpoint: One decoded discovery report entry, before checking its shape.
        service: Selected API endpoint and protocol to match.
        openapi_paths: Declared paths indexed by path, with the HTTP methods under each path.
    """
    if not isinstance(endpoint, dict):
        return False
    recorded_origin = endpoint.get("origin")
    recorded_path = endpoint.get("path")
    if not isinstance(recorded_origin, str) or not isinstance(recorded_path, str) or not recorded_path.startswith("/"):
        return False
    try:
        if origin(recorded_origin) != origin(service.endpoint):
            return False
    except BrowserError:
        return False
    service_path = urlsplit(service.endpoint).path or "/"
    if service.protocol is Protocol.GRAPHQL:
        return bool(endpoint.get("graphql")) and recorded_path == service_path
    if endpoint.get("graphql") or endpoint.get("graphqlUnmodeled") or not openapi_paths:
        return False

    recorded_method = str(endpoint.get("method", "")).lower()
    path_parameter = re.compile(r"\{[^/{}]+\}")
    captured_template = path_parameter.sub("{}", recorded_path)
    api_base_path = service_path.rstrip("/")
    # Extension keys are metadata, even when they resemble an operation.
    declared_paths = ((path, methods) for path, methods in openapi_paths.items() if path.startswith("/"))
    same_template = (path_parameter.sub("{}", api_base_path + path) == captured_template for path, methods in declared_paths if recorded_method in methods)
    return any(same_template)
