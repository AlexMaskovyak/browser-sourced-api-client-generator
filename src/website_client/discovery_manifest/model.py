"""Construct manifest entries and canonical content identities."""

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..browser import BrowserError, origin

FORMAT = "website-client-discovery"
VERSION = 1
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
PRODUCER = {"name": "website-client", "version": "0.1.0"}
SCHEMA_PATH = Path(__file__).parent.parent / "schemas" / "discovery-bundle-v1.schema.json"


def encoded(value: object) -> str:
    """Return canonical JSON with stable key order and one trailing newline.

    Args:
        value: JSON-compatible data to serialize. Numeric values must be finite.
    """
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def sha256(text: str) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of UTF-8 text.

    Args:
        text: Exact document content or identity text to hash.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest(bundle: dict[str, Any]) -> str:
    """Return the SHA-256 digest of a source manifest's canonical JSON.

    Args:
        bundle: A decoded manifest object, such as the dictionary returned by new_bundle().
    """
    return sha256(encoded(bundle))


def endpoint_url(url: str) -> str:
    """Return an HTTPS endpoint with a lowercase host and '/' for an empty path.

    Args:
        url: API address. The default HTTPS port is omitted from the result.

    Raises:
        BrowserError: The URL is invalid or contains query values.
    """
    origin(url)
    parsed = urlsplit(url)
    if parsed.query:
        raise BrowserError("Service endpoints cannot include query values.")
    authority = parsed.hostname.lower()
    if ":" in authority:
        authority = "[" + authority + "]"
    if parsed.port and parsed.port != 443:
        authority += ":" + str(parsed.port)
    return urlunsplit(("https", authority, parsed.path or "/", "", ""))


def observed_endpoint(url: str) -> str:
    """Return a canonical HTTPS endpoint pattern for an observed request.

    Args:
        url: Observed request URL.

    Returns:
        An HTTPS URL that retains nondefault ports and omits the query string
        and fragment. Likely identifiers become path parameters. For example,
        https://example.test:8443/orders/42?view=summary becomes
        https://example.test:8443/orders/{id_2}. A GraphQL URL such as
        https://example.test/graphql?operation=List keeps its /graphql path.

    Raises:
        BrowserError: The result cannot be represented as a valid HTTPS endpoint.
        ValueError: The address cannot be parsed or its path is used for authentication.
    """
    from ..discovery import route

    parsed = urlsplit(url)
    address_without_query_or_fragment = urlunsplit(parsed._replace(query="", fragment=""))
    base, path, _parameters = route(address_without_query_or_fragment)
    return endpoint_url(base + path)


def artifact(
    name: str,
    kind: str,
    content: str,
    source: str,
    *,
    locations: Iterable[str] = (),
    derived_from: Iterable[str] = (),
    producer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a serialized manifest document with content hashes and source details.

    Args:
        name: Filename to use for the document within the manifest.
        kind: Manifest document kind, such as openapi or graphql-schema.
        content: Exact UTF-8 text of the document.
        source: Keyword describing how the document was obtained, such as external.
        locations: URLs associated with the document.
        derived_from: IDs of existing documents used to create this document.
        producer: Dictionary with string keys and values for "name" and "version".
            Omit to record the generator as the producer.

    Returns:
        A dictionary with string keys:

        - "id": The document ID string, derived from its kind, name and content.
        - "name": The document filename as a string.
        - "kind": The document kind as a string, such as "openapi" or "graphql-schema".
        - "content": The exact document text as a string.
        - "sha256": The lowercase hexadecimal SHA-256 of the UTF-8 content bytes.
        - "provenance": A dictionary describing where the document came from.
          "source" is the source category string. "locations" is a list of
          location strings, such as URLs, and "derivedFrom" is a list of
          source document ID strings.
          Both lists are sorted and deduplicated and can be empty. "producers"
          is a one-item list containing a dictionary with string "name" and "version".
    """
    from .records import Artifact, Kind, Producer, Source

    try:
        document_kind = Kind(kind)
        document_source = Source(source)
    except (ValueError, TypeError):
        raise BrowserError("Unknown artifact kind or source.") from None
    return Artifact.create(
        name,
        document_kind,
        content,
        document_source,
        locations=tuple(locations),
        derived_from=tuple(derived_from),
        producer=Producer.from_dict(producer) if producer is not None else None,
    ).to_dict()


def service(
    protocol: str,
    endpoint: str,
    schema: str | None = None,
    operations: Iterable[str] = (),
    confidence: str = "external",
    identifier: str | None = None,
) -> dict[str, Any]:
    """Build a service's JSON mapping with its endpoint and document references.

    Args:
        protocol: Service protocol, openapi or graphql.
        endpoint: HTTPS address of the API.
        schema: ID of the schema document, if one is available.
        operations: IDs of the service's operation documents.
        confidence: How the definition was obtained. One of "published",
            "inferred", "external", "observed" or "declared".
        identifier: Service ID override. Omit to derive it from protocol and endpoint.

    Returns:
        A dictionary with string keys:

        - "id": The service ID string.
        - "protocol": "openapi" or "graphql".
        - "endpoint": The canonical HTTPS URL string.
        - "schemaArtifact": The schema document ID string, or None if no schema is assigned.
        - "operationArtifacts": A list of operation document ID strings, deduplicated
          in first-seen order. An empty list means there are no assigned operation documents.
        - "confidence": The string describing how the API definition was obtained.

        This factory omits normalization fields such as "status" and "issues".
    """
    from .records import Confidence, Protocol, Service

    try:
        service_protocol = Protocol(protocol)
        evidence_confidence = Confidence(confidence)
    except (ValueError, TypeError):
        raise BrowserError("Unknown service protocol or confidence.") from None
    return Service.create(
        service_protocol,
        endpoint,
        schema,
        tuple(operations),
        evidence_confidence,
        identifier,
    ).to_dict()


def new_bundle(
    artifacts: Iterable[dict[str, Any]] = (),
    services: Iterable[dict[str, Any]] = (),
    producer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a version 1 discovery manifest from documents and API services.

    To associate an OpenAPI definition with a service, pass the dictionary from
    artifact() in artifacts and use its "id" as the schema argument to service().

    Args:
        artifacts: An iterable of document dictionaries in the shape returned by artifact().
        services: An iterable of service dictionaries in the shape returned by service().
            Each schema or operation document ID must identify a document in artifacts.
        producer: Dictionary with string keys and values for "name" and "version".
            Omit to record the generator as the producer.

    Returns:
        A dictionary with these seven top-level string keys:

        - "format": The string "website-client-discovery".
        - "version": The integer 1.
        - "stage": The string "discovery".
        - "producer": A dictionary with the tool's "name" and "version" strings.
        - "createdAt": An ISO 8601 timestamp string for the current time in UTC.
        - "artifacts": A list of document dictionaries with "id", "name", "kind",
          "content", "sha256" and nested "provenance" as described by artifact().
          A supplied "provenance" can contain zero or more producer dictionaries
          in its "producers" list, within the schema's limits.
        - "services": A list of service dictionaries with "id", "protocol", "endpoint",
          "schemaArtifact", "operationArtifacts" and "confidence" as described by service().

        Lists keep input order. "artifacts" and "services" are empty when no
        records are supplied for that list. This factory omits the top-level "sourceBundles"
        and "normalization" keys.

        A supplied service can include optional fields. "status" is a
        readiness string ("ready", "review_required" or "blocked"). "issues"
        lists diagnostic strings and "operationNames" lists operation name
        strings. "sourceSchemaArtifact" identifies the original schema document
        and "compiledOperationsArtifact" identifies the compiled operation document.
        Both references are document ID strings. See Service and
        discovery-bundle-v1.schema.json for the record definition.

    Raises:
        BrowserError: A document or service is invalid or a document reference is missing.
    """
    from .records import Artifact, Manifest, Producer, Service

    return Manifest.create(
        tuple(Artifact.from_dict(item) for item in artifacts),
        tuple(Service.from_dict(item) for item in services),
        Producer.from_dict(producer) if producer is not None else None,
    ).to_dict()
