"""Offline command orchestration for interoperable discovery producers."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from .browser import BrowserError
from .definitions import MAX_API_DOCUMENT_BYTES, graphql_schema, openapi_document
from .discovery_manifest import digest, encoded, endpoint_url, merge_manifests, read_manifest, read_text, write_manifest
from .discovery_manifest.merging import MAX_MERGE_MANIFESTS
from .discovery_manifest.model import MAX_MANIFEST_BYTES
from .discovery_manifest.records import Artifact, Kind, Manifest, Producer, Protocol, Service, Source
from .normalization import normalize_manifest, select_service


def add_commands(
    commands: argparse._SubParsersAction,
    generate_command: argparse.ArgumentParser,
    definition: argparse._MutuallyExclusiveGroup,
) -> None:
    """Register offline pipeline commands on the generator's CLI.

    Args:
        commands: Top-level subcommands to add `import` and `normalize` to.
        generate_command: Existing `generate` parser to add service selection to.
        definition: Mutually exclusive generation inputs, including `--manifest`.
    """
    definition.add_argument(
        "--manifest",
        help="Discovery manifest JSON file, directory containing manifest.json, or '-' for stdin.",
    )
    generate_command.add_argument("--service", help="Service ID when more than one API is generation-ready.")
    generate_command.add_argument(
        "--allow-inferred",
        action="store_true",
        help="Generate a reviewed inferred OpenAPI contract.",
    )
    normalize = commands.add_parser(
        "normalize",
        help="Validate and combine discovery manifests without opening a browser.",
        description=(
            "Validate definitions and assign generation status to each API. Reads discovery manifests "
            "and writes one manifest JSON document. Sends no API requests; blocked APIs remain in the output for inspection."
        ),
    )
    normalize.add_argument(
        "--input",
        action="append",
        help="Manifest file/directory or '-'; repeat to combine inputs. Default stdin.",
    )
    normalize.add_argument("--output", default="-", help="New normalized JSON file; default stdout.")
    normalize.add_argument(
        "--bind-schema",
        action="append",
        default=[],
        help="Assign a schema document with SERVICE_ID=DOCUMENT_ID_OR_NAME. IDs and names are in the manifest.",
    )
    normalize.add_argument(
        "--bind-operations",
        action="append",
        default=[],
        help="Assign GraphQL operations with SERVICE_ID=DOCUMENT_ID_OR_NAME. IDs and names are in the manifest.",
    )
    imported = commands.add_parser(
        "import",
        help="Create a manifest from operations or an API definition.",
        description=(
            "Read OpenAPI, GraphQL operations, or an optional GraphQL schema and write manifest JSON. "
            "Sends no API requests. Use --endpoint for GraphQL or OpenAPI without absolute server URLs."
        ),
    )
    source = imported.add_mutually_exclusive_group()
    source.add_argument("--openapi", help="Local OpenAPI JSON/YAML file, or '-' for stdin.")
    source.add_argument(
        "--graphql-schema",
        help="GraphQL SDL/introspection JSON file, or '-' for stdin.",
    )
    imported.add_argument(
        "--operations",
        help="GraphQL operation file, or '-' for stdin. Can be supplied alone with --endpoint; a schema is optional.",
    )
    imported.add_argument(
        "--endpoint",
        help="HTTPS API base URL or GraphQL endpoint. Required for GraphQL; overrides OpenAPI server selection.",
    )
    imported.add_argument(
        "--service-id",
        help="Stable service ID; default derived from protocol and endpoint.",
    )
    imported.add_argument(
        "--producer",
        default="external-definition",
        help="Name of the upstream producer.",
    )
    imported.add_argument(
        "--producer-version",
        default="unspecified",
        help="Upstream producer version or release identifier.",
    )
    imported.add_argument("--output", default="-", help="New manifest JSON file; default stdout.")


def import_definition(options: argparse.Namespace) -> Manifest:
    """Convert local definitions into a portable manifest with explicit endpoint ownership.

    Args:
        options: Parsed `import` inputs, endpoint override and source description.

    Returns:
        A discovery manifest with each API linked to its imported documents.
        GraphQL can supply named operations without a schema.

    Raises:
        BrowserError: An input is missing, invalid or cannot be associated with an API.
    """
    if not (options.openapi or options.graphql_schema or options.operations):
        raise BrowserError("Supply --operations, --openapi or --graphql-schema.")
    if options.operations and not options.openapi and not options.graphql_schema:
        from .operation_contracts import compile_operations

        if not options.endpoint:
            raise BrowserError("Operation import requires --endpoint.")
        text = read_text(options.operations, MAX_API_DOCUMENT_BYTES)
        try:
            compile_operations((text,))
        except ValueError as error:
            raise BrowserError(str(error)) from None
        producer = Producer(options.producer, options.producer_version)
        endpoint = endpoint_url(options.endpoint)
        document = Artifact.create(
            "imported-operations.graphql",
            Kind.GRAPHQL_OPERATIONS,
            text,
            Source.EXTERNAL,
            locations=(endpoint,),
            producer=producer,
        )
        return Manifest.create(
            (document,),
            (Service.create(Protocol.GRAPHQL, endpoint, operations=(document.id,)),),
            producer,
        )
    source_path = options.openapi or options.graphql_schema
    if options.operations and options.openapi:
        raise BrowserError("--operations is only used with GraphQL.")
    if source_path == "-" and options.operations == "-":
        raise BrowserError("Only one imported document can use stdin.")
    source = read_text(source_path, MAX_API_DOCUMENT_BYTES)
    producer = Producer(options.producer, options.producer_version)
    if options.openapi:
        spec = openapi_document(source)
        endpoints = [options.endpoint] if options.endpoint else [item["url"] for item in spec.get("servers", [])]
        if not endpoints:
            raise BrowserError("Supply --endpoint when the OpenAPI document has no absolute server URL.")
        if options.service_id and len(endpoints) != 1:
            raise BrowserError("Use --endpoint to select one server with --service-id.")
        endpoints = [endpoint_url(value) for value in endpoints]
        item = Artifact.create(
            "imported-openapi.yaml",
            Kind.OPENAPI,
            source,
            Source.EXTERNAL,
            locations=tuple(endpoints),
            producer=producer,
        )
        return Manifest.create(
            (item,),
            tuple(Service.create(Protocol.OPENAPI, endpoint, item.id, identifier=options.service_id) for endpoint in endpoints),
            producer,
        )
    if not options.endpoint:
        raise BrowserError("GraphQL import requires --endpoint for schema/operation association.")
    endpoint = endpoint_url(options.endpoint)
    graphql_schema(source)
    schema = Artifact.create(
        "imported-schema.graphql",
        Kind.GRAPHQL_SCHEMA,
        source,
        Source.EXTERNAL,
        locations=(endpoint,),
        producer=producer,
    )
    artifacts, documents = (schema,), ()
    if options.operations:
        document = Artifact.create(
            "imported-operations.graphql",
            Kind.GRAPHQL_OPERATIONS,
            read_text(options.operations, MAX_API_DOCUMENT_BYTES),
            Source.EXTERNAL,
            locations=(endpoint,),
            producer=producer,
        )
        artifacts += (document,)
        documents += (document.id,)
    return Manifest.create(
        artifacts,
        (Service.create(Protocol.GRAPHQL, endpoint, schema.id, documents),),
        producer,
    )


def run_offline(
    options: argparse.Namespace,
    *,
    max_manifest_count: int = MAX_MERGE_MANIFESTS,
    max_manifest_bytes: int = MAX_MANIFEST_BYTES,
) -> None:
    """Run `import` or `normalize` and write one manifest to the requested destination.

    Args:
        options: Parsed command, inputs and destination. A destination of `-`
            writes JSON to stdout. Normalization prints service statuses to stderr.
        max_manifest_count: Maximum number of inputs to normalize at once.
        max_manifest_bytes: Maximum combined bytes in canonical manifest JSON.

    Raises:
        BrowserError: An input is invalid, exceeds a limit or cannot be combined.
    """
    if options.command == "import":
        imported_manifest = import_definition(options)
        write_manifest(imported_manifest, options.output)
        return

    manifest_paths = options.input or ["-"]
    if len(manifest_paths) > max_manifest_count:
        raise BrowserError(f"Merge at most {max_manifest_count} manifests.")
    if manifest_paths.count("-") > 1:
        raise BrowserError("Only one manifest input can use stdin.")

    manifests = []
    remaining_input_bytes = max_manifest_bytes
    for path in manifest_paths:
        manifest = read_manifest(path, limit=remaining_input_bytes)
        # The merger counts the canonical UTF-8 form. Debit that size before
        # opening the next input, even when the source file used less whitespace.
        canonical_json_bytes = encoded(manifest.to_dict()).encode("utf-8")
        remaining_input_bytes -= len(canonical_json_bytes)
        manifests.append(manifest)

    merged_manifest = merge_manifests(tuple(manifests))
    normalized_manifest = normalize_manifest(
        merged_manifest,
        bind_schema=options.bind_schema,
        bind_operations=options.bind_operations,
    )
    service_summaries = (f"{service.id} [{service.protocol.value} {service.endpoint}]:{service.status.value}" for service in normalized_manifest.services)
    summary = "; ".join(service_summaries)
    print("Normalized services: " + (summary or "none"), file=sys.stderr)
    write_manifest(normalized_manifest, options.output)


def artifact_reference(document: Artifact) -> dict[str, object]:
    """Describe a source document in the generated project's `generation.json`.

    Args:
        document: Manifest document whose source contributed to the generated package.

    Returns:
        A dictionary with string keys. `id` is the document ID string and `sha256`
        is the hexadecimal content digest. `provenance` is a dictionary containing
        the acquisition method string `source`, the string lists `locations` and
        `derivedFrom` (source locations and parent document IDs), and `producers`,
        a list of dictionaries with `name` and `version` strings.
    """
    return {
        "id": document.id,
        "sha256": document.sha256,
        "provenance": document.provenance.to_dict(),
    }


def generate_from_manifest(source: str | Path, output: str | Path, name: str, identifier: str | None = None, allow_inferred: bool = False) -> dict[str, Any]:
    """Normalize saved inputs, select one service and dispatch its SDK backend.

    Without a GraphQL schema, compile captured operation documents directly. With
    a full schema, use the schema-backed generator. Preserve source hashes in the
    generation report; refuse unusable or ambiguous services before publication.

    Args:
        source: Manifest file, directory containing manifest.json, or '-' for stdin.
        output: New directory where the generated package is published.
        name: Distribution and installed command name.
        identifier: Service ID when the manifest contains multiple APIs.
        allow_inferred: Permit generation from an inferred API definition.

    Returns:
        A dictionary with string keys, written to `generation.json` and printed
        by the CLI. All backends include these keys:

        - `generator` and `generatorVersion`: Strings naming the SDK generator
          and its installed version.
        - `generationMode`: String identifying `openapi`, `graphql-schema` or
          `operation-documents`. `operations` lists the generated operation names
          as strings and can be empty. `liveVerified` is False because generation
          does not test the live service.
        - `lineage`: Dictionary identifying the manifest evidence. The strings
          `inputManifestSha256` and `normalizedManifestSha256` are hexadecimal hashes of
          the manifest's canonical JSON before and after normalization.
          `manifestHashFormat` is the string `website-client-canonical-json-v1`.
          `producer` has the original manifest's producer `name` and `version`
          strings. `sourceManifests` lists source manifests recorded by
          normalization, each with a `sha256` string, a `producer` dictionary
          and a `createdAt` timestamp string.

        Within `lineage`, `service` is a dictionary with `id`, `protocol`,
        `endpoint`, `confidence` and `status` strings for the selected service.
        `schemaArtifact` identifies the normalized definition given to the
        generator, and `sourceSchemaArtifact` identifies the original definition.
        Each is a dictionary shaped like `artifact_reference` or None when absent.
        `operationArtifacts` lists references to the assigned operation documents,
        `unassignedArtifacts` lists unassigned document ID strings, and
        `otherServices` lists dictionaries with `id` and `status` strings.
        Each list is empty when there are no corresponding records.

        OpenAPI adds `definitionSha256` (the definition's hexadecimal digest)
        and `definitionValidated` (True). Schema-backed GraphQL adds that same
        definition digest, `schemaValidated` (True), and the hexadecimal
        `operationsSha256` and `generatedOperationsSha256` digests for input and
        generated operation text. GraphQL without a schema adds `schemaValidated`
        (False), `responseModels` (the string `JSON dictionaries`),
        `operationsSha256` (the hexadecimal digest of canonical request metadata),
        `operationDocumentSha256` (a dictionary from each operation name to the
        hexadecimal digest of its compiled document text), and `limitations`
        (a list of strings explaining what could not be validated).
    """
    from .generation import generate

    original = read_manifest(source)
    normalized = normalize_manifest(original)
    target = select_service(normalized, identifier, allow_inferred=allow_inferred)
    artifacts = {item.id: item for item in normalized.artifacts}
    schema = artifacts.get(target.schema_artifact)
    operations = artifacts.get(target.compiled_operations_artifact)
    if normalized.normalization is None:
        raise BrowserError("Selected manifest has no normalization result.")
    lineage = {
        "inputManifestSha256": digest(original.to_dict()),
        "normalizedManifestSha256": digest(normalized.to_dict()),
        "producer": original.producer.to_dict(),
        "sourceManifests": [item.to_dict() for item in normalized.source_manifests or ()],
        "manifestHashFormat": "website-client-canonical-json-v1",
        "service": {
            "id": target.id,
            "protocol": target.protocol.value,
            "endpoint": target.endpoint,
            "confidence": target.confidence.value,
            "status": target.status.value,
        },
        "schemaArtifact": artifact_reference(schema) if schema else None,
        "sourceSchemaArtifact": (artifact_reference(artifacts[target.source_schema_artifact]) if target.source_schema_artifact else None),
        "operationArtifacts": [artifact_reference(artifacts[ref]) for ref in target.operation_artifacts],
        "unassignedArtifacts": list(normalized.normalization.unassigned_artifacts),
        "otherServices": [{"id": item.id, "status": item.status.value} for item in normalized.services if item.id != target.id],
    }
    print(
        "Generating service " + target.id + "; unassigned contract artifacts: " + str(len(normalized.normalization.unassigned_artifacts)),
        file=sys.stderr,
    )
    if target.protocol is Protocol.GRAPHQL and schema is None:
        from .operation_generation import generate_operation_client

        return generate_operation_client(original, target, output, name, lineage)
    if schema is None:
        raise BrowserError("Selected API has no usable HTTP definition.")
    from .manifest_capture import captured_website

    if target.protocol is Protocol.OPENAPI:
        from .generation import generate_openapi_client

        website = captured_website(original, target, openapi_paths=json.loads(schema.content).get("paths", {}))
        return generate_openapi_client(
            output,
            name,
            schema.content,
            website=website,
            api_base_url=target.endpoint if website else None,
            lineage=lineage,
        )
    from .operation_requests import request_styles

    website = captured_website(original, target)

    with tempfile.TemporaryDirectory(prefix="website-client-contract-") as directory:
        root = Path(directory)
        schema_path = root / "schema"
        schema_path.write_text(schema.content, encoding="utf-8")
        if operations is None:
            raise BrowserError("Selected GraphQL API has no validated operation document.")
        operations_path = root / "operations.graphql"
        operations_path.write_text(operations.content, encoding="utf-8")
        return generate(
            output,
            name,
            schema=schema_path,
            operations=operations_path,
            lineage=lineage,
            website=website,
            api_endpoint=target.endpoint if website else None,
            observed_request_styles=request_styles(original, target.endpoint) if website else None,
            recorded_operations=tuple(artifacts[ref].content for ref in target.operation_artifacts) if website else (),
        )
