"""Construct manifest entries and canonical content identities."""

from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .records import Artifact, Manifest, Producer, Service
from .wire_format import FORMAT, MAX_ARTIFACT_BYTES, MAX_BUNDLE_BYTES, PRODUCER, SCHEMA_PATH, VERSION, encoded, endpoint_url, sha256

__all__ = [
    "FORMAT",
    "MAX_ARTIFACT_BYTES",
    "MAX_BUNDLE_BYTES",
    "PRODUCER",
    "SCHEMA_PATH",
    "VERSION",
    "digest",
    "encoded",
    "endpoint_url",
    "new_bundle",
    "observed_endpoint",
    "sha256",
]


def digest(bundle: dict[str, Any]) -> str:
    """Return the SHA-256 digest of a source manifest's canonical JSON.

    Args:
        bundle: A decoded manifest object, such as the dictionary returned by new_bundle().
    """
    return sha256(encoded(bundle))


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


def new_bundle(
    artifacts: Iterable[Artifact | dict[str, Any]] = (),
    services: Iterable[Service | dict[str, Any]] = (),
    producer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a version 1 discovery manifest from documents and API services.

    To associate an OpenAPI definition with a service, include the record from Artifact.create() and pass its id as the schema argument to Service.create().

    Args:
        artifacts: Artifact records or decoded version 1 document dictionaries.
        services: Service records or decoded version 1 service dictionaries.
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
          "content", "sha256" and nested "provenance" as defined in discovery-bundle-v1.schema.json.
          A supplied "provenance" can contain zero or more producer dictionaries
          in its "producers" list, within the schema's limits.
        - "services": A list of service dictionaries with "id", "protocol", "endpoint",
          "schemaArtifact", "operationArtifacts" and "confidence". The schema reference can be null and the operation list can be empty.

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
    document_records = tuple(item if type(item) is Artifact else Artifact.from_dict(item) for item in artifacts)
    service_records = tuple(item if type(item) is Service else Service.from_dict(item) for item in services)
    producer_record = Producer.from_dict(producer) if producer is not None else None
    return Manifest.create(document_records, service_records, producer_record).to_dict()
