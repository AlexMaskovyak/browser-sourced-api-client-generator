"""Build API manifests from the shared synthetic API definitions."""

import json
from pathlib import Path
from typing import Any

from website_client.discovery_manifest import artifact, encoded, new_bundle, service

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def graphql_bundle(
    endpoint: str = "https://example.test/graphql",
    *,
    schema: bool = True,
    operations: bool = True,
    fixtures: Path = FIXTURES,
) -> dict[str, Any]:
    """Return a manifest for one GraphQL service and the requested documents.

    Args:
        endpoint: Synthetic GraphQL endpoint used by the service.
        schema: Include the sample schema document.
        operations: Include the sample operation documents.
        fixtures: Directory containing the schema and operation files.
    """
    definition = (
        artifact(
            "schema.graphql",
            "graphql-schema",
            (fixtures / "schema.graphql").read_text(),
            "external",
        )
        if schema
        else None
    )
    document = (
        artifact(
            "operations.graphql",
            "graphql-operations",
            (fixtures / "operations.graphql").read_text(),
            "external",
        )
        if operations
        else None
    )
    artifacts = [item for item in (definition, document) if item]
    return new_bundle(
        artifacts,
        [
            service(
                "graphql",
                endpoint,
                definition["id"] if definition else None,
                [document["id"]] if document else [],
            )
        ],
    )


def openapi_bundle(
    *,
    inferred: bool = False,
    paths: dict[str, Any] | None = None,
    fixtures: Path = FIXTURES,
) -> dict[str, Any]:
    """Return a manifest for one OpenAPI service and its sample definition.

    Args:
        inferred: Mark the definition as inferred rather than externally supplied.
        paths: Replacement OpenAPI routes. Omit to retain the sample's routes.
        fixtures: Directory containing the OpenAPI definition.
    """
    spec = json.loads((fixtures / "openapi.json").read_text())
    if paths is not None:
        spec["paths"] = paths
    if inferred:
        spec["x-discovery-inferred"] = True
    item = artifact("openapi.json", "openapi", encoded(spec), "inferred" if inferred else "external")
    return new_bundle(
        [item],
        [
            service(
                "openapi",
                "https://example.test",
                item["id"],
                confidence="inferred" if inferred else "external",
            )
        ],
    )
