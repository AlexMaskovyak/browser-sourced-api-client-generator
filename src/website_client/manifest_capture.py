"""Build the portable handoff from discovery's evidence and exported files."""

import json
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace
from itertools import chain
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

from .browser import BrowserError, origin
from .definitions import graphql_schema, openapi_document
from .discovery_manifest import observed_endpoint, sha256
from .discovery_manifest.records import Artifact, Confidence, Exchange, Kind, Manifest, Protocol, Service, Source

if TYPE_CHECKING:
    from .discovery import Discovery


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
    paths_by_artifact: dict[str, Mapping[str, Collection[str]]] = {}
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
            sources = locations(discovery.definition_sources.get(("openapi", sha256(canonical)), ()))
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
            paths_by_artifact[item.id] = spec.get("paths", {})
            # Published server URLs own the API address; relative URLs require
            # the observed specification location. Unresolved definitions stay
            # in the manifest for explicit binding instead of guessed endpoints.
            bases = sources or [""]
            for server in spec.get("servers", [{"url": "/"}]):
                for base in bases:
                    try:
                        endpoint = observed_endpoint(urljoin(base, server["url"]))
                        target = Service.create(
                            Protocol.OPENAPI,
                            endpoint,
                            item.id,
                            confidence=Confidence.INFERRED if inferred else Confidence.PUBLISHED,
                        )
                    except (BrowserError, KeyError, ValueError):
                        continue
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


def _attach_exchanges(
    discovery: "Discovery",
    artifacts: Iterable[Artifact],
    services: Iterable[Service],
    paths_by_artifact: Mapping[str, Mapping[str, Collection[str]]],
) -> tuple[Service, ...]:
    """Return services with matching exchanges, leaving them unchanged without the captured HAR.

    Args:
        discovery: Captured endpoint observations and exchange IDs.
        artifacts: Documents available to reference by ID.
        services: Bound REST and GraphQL services.
        paths_by_artifact: OpenAPI route and method mappings keyed by definition ID.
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
    paths_by_artifact: Mapping[str, Mapping[str, Collection[str]]],
    source_ids: tuple[str, ...],
) -> Service:
    """Return a service with its observed exchanges, including an empty inventory for no matches.

    Args:
        discovery: Capture with finalized endpoint identities.
        service: Bound service to copy.
        paths_by_artifact: OpenAPI methods by definition ID and path, empty for GraphQL.
        source_ids: Sorted IDs of matching sanitized HAR files.
    """
    paths = paths_by_artifact.get(service.schema_artifact or "", {})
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
    endpoints = discovery.endpoints.items()
    matching_routes = (route for route, endpoint in endpoints if observed_service(endpoint, service, paths))
    ids_by_route = (discovery.exchange_ids.get(route, ()) for route in matching_routes)
    all_ids = chain.from_iterable(ids_by_route)
    unique_ids = set(all_ids)
    return sorted(unique_ids)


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
    return any(
        recorded_method in methods and path_parameter.sub("{}", api_base_path + declared_path) == captured_template
        for declared_path, methods in openapi_paths.items()
    )
