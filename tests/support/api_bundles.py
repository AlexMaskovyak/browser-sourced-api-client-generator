"""Build API manifests from the shared synthetic API definitions."""

import json
from pathlib import Path

from website_client.discovery_manifest import encoded
from website_client.discovery_manifest.records import Artifact, Confidence, Kind, Manifest, Protocol, Service, Source
from website_client.discovery_manifest.wire_format import JSONValue, ManifestJSON

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def graphql_bundle(
    endpoint: str = "https://example.test/graphql",
    *,
    schema: bool = True,
    operations: bool = True,
    fixtures: Path = FIXTURES,
) -> ManifestJSON:
    """Return a manifest for one GraphQL service and the requested documents.

    Args:
        endpoint: Synthetic GraphQL endpoint used by the service.
        schema: Include the sample schema document.
        operations: Include the sample operation documents.
        fixtures: Directory containing the schema and operation files.

    Returns:
        A serialized discovery manifest. "services" contains
        one service dictionary with "protocol": "graphql", the canonical
        "endpoint" URL and "confidence": "external". "artifacts" is a list
        containing the selected "graphql-schema" and "graphql-operations"
        document dictionaries in that order.

        The service's "schemaArtifact" is the schema document's ID string
        or None. "operationArtifacts" is a one-item list of operation document
        IDs when operations are included, or an empty list. When both documents
        are excluded, "artifacts" is empty and the service is still present.
    """
    schema_document = (
        Artifact.create(
            "schema.graphql",
            Kind.GRAPHQL_SCHEMA,
            (fixtures / "schema.graphql").read_text(),
            Source.EXTERNAL,
        )
        if schema
        else None
    )
    operations_document = (
        Artifact.create(
            "operations.graphql",
            Kind.GRAPHQL_OPERATIONS,
            (fixtures / "operations.graphql").read_text(),
            Source.EXTERNAL,
        )
        if operations
        else None
    )
    artifacts = tuple(document for document in (schema_document, operations_document) if document is not None)
    schema_id = schema_document.id if schema_document is not None else None
    operation_ids = (operations_document.id,) if operations_document is not None else ()
    service = Service.create(Protocol.GRAPHQL, endpoint, schema=schema_id, operations=operation_ids)
    return Manifest.create(artifacts, (service,)).to_dict()


def openapi_bundle(
    *,
    inferred: bool = False,
    paths: dict[str, JSONValue] | None = None,
    fixtures: Path = FIXTURES,
) -> ManifestJSON:
    """Return a manifest for one OpenAPI service and its sample definition.

    Args:
        inferred: Mark the definition as inferred rather than externally supplied.
        paths: Replacement OpenAPI paths object, keyed by route template such as
            /orders/{order_id}. Omit to retain the sample's routes.
        fixtures: Directory containing the OpenAPI definition.

    Returns:
        A serialized discovery manifest. "artifacts" contains
        one "openapi" document dictionary whose "content" is the definition's
        JSON text, with the supplied paths if any. "services" contains one
        service with "protocol": "openapi", "endpoint": "https://example.test/",
        "schemaArtifact" set to the document's ID string, and an empty
        "operationArtifacts" list. The service's "confidence" and the document's
        "provenance" field's "source" are "inferred" when inferred is true and
        "external" otherwise.
    """
    spec = json.loads((fixtures / "openapi.json").read_text())
    if paths is not None:
        spec["paths"] = paths
    if inferred:
        spec["x-discovery-inferred"] = True
    schema_document = Artifact.create(
        "openapi.json",
        Kind.OPENAPI,
        encoded(spec),
        Source.INFERRED if inferred else Source.EXTERNAL,
    )
    service = Service.create(
        Protocol.OPENAPI,
        "https://example.test",
        schema=schema_document.id,
        confidence=Confidence.INFERRED if inferred else Confidence.EXTERNAL,
    )
    return Manifest.create((schema_document,), (service,)).to_dict()
