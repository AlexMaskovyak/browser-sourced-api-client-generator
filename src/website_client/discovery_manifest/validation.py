"""Validate the public versioned format, hashes and evidence references."""

import json
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from ..browser import BrowserError
from .model import MAX_ARTIFACT_BYTES, MAX_BUNDLE_BYTES, SCHEMA_PATH, encoded, endpoint_url, sha256


@cache
def manifest_schema(*, schema_path: Path = SCHEMA_PATH) -> dict[str, Any]:
    """Load and cache the version 1 JSON Schema by file path.

    Args:
        schema_path: Package file containing the manifest schema and its definitions.
    """
    return json.loads(schema_path.read_text())


@cache
def record_validator(pointer: str) -> Draft202012Validator:
    """Build a cached validator for one record type and its shared definitions.

    Args:
        pointer: JSON pointer to the record schema within the bundled document.
    """
    schema = manifest_schema()
    definition = schema
    for part in pointer.removeprefix("#/").split("/"):
        definition = definition[part]
    return Draft202012Validator(
        {"$ref": "#/$defs/record", "$defs": {**schema["$defs"], "record": definition}},
        format_checker=FormatChecker(),
    )


def validate_record(pointer: str, value: object) -> None:
    """Require data that satisfies the selected version 1 record schema.

    Args:
        pointer: JSON pointer to the applicable record schema.
        value: Decoded JSON value to validate.

    Raises:
        BrowserError: The value fails the selected schema.
    """
    if next(record_validator(pointer).iter_errors(value), None):
        raise BrowserError("Invalid manifest record; check the version 1 format.")


def validate_bundle(
    value: object,
    *,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
    max_artifact_bytes: int = MAX_ARTIFACT_BYTES,
) -> dict[str, Any]:
    """Validate a manifest's JSON structure and the relationships between its records.

    Args:
        value: Decoded JSON value to validate as a manifest.
        max_bundle_bytes: Maximum bytes in the canonical JSON manifest.
        max_artifact_bytes: Maximum UTF-8 bytes in each stored document.

    Returns:
        The original manifest mapping after validation.

    Raises:
        BrowserError: The version, format, hash, endpoint, size or reference is invalid.
    """
    schema = manifest_schema()
    supported_version = schema["properties"]["version"]["const"]
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != supported_version:
        raise BrowserError(f"Unsupported discovery bundle version; expected version {supported_version}.")
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    if next(validator.iter_errors(value), None):
        raise BrowserError("Invalid discovery bundle. Check discovery-bundle-v1.schema.json.")
    if len(encoded(value).encode()) > max_bundle_bytes:
        raise BrowserError(f"Discovery bundle exceeds the {max_bundle_bytes:,}-byte limit.")

    artifacts = _index_artifacts(value["artifacts"], max_artifact_bytes)
    _validate_services(value["services"], artifacts)
    _validate_provenance(artifacts)
    return value


def _index_artifacts(documents: list[dict[str, Any]], max_artifact_bytes: int) -> dict[str, dict[str, Any]]:
    """Return manifest documents indexed by their verified IDs.

    Args:
        documents: Documents that have passed the structural schema check.
        max_artifact_bytes: Maximum UTF-8 bytes in one document.

    Raises:
        BrowserError: A document ID repeats, its content is too large or its hash differs.
    """
    artifacts = {}
    for item in documents:
        if item["id"] in artifacts:
            raise BrowserError("Duplicate artifact ID.")
        if len(item["content"].encode()) > max_artifact_bytes:
            raise BrowserError(f"Artifact exceeds the {max_artifact_bytes:,}-byte limit.")
        if sha256(item["content"]) != item["sha256"]:
            raise BrowserError("Artifact hash mismatch; no generation was performed.")
        artifacts[item["id"]] = item
    return artifacts


def _validate_services(services: list[dict[str, Any]], artifacts: dict[str, dict[str, Any]]) -> None:
    """Require unique services with canonical endpoints and existing documents.

    Args:
        services: Manifest service records that have passed structural validation.
        artifacts: Stored documents keyed by verified document ID.

    Raises:
        BrowserError: A service has an invalid endpoint, duplicate ID or missing document.
    """
    ids = set()
    for target in services:
        if endpoint_url(target["endpoint"]) != target["endpoint"]:
            raise BrowserError("Service endpoints must be canonical HTTPS URLs with '/' for an empty path and no default :443 port.")
        if target["id"] in ids:
            raise BrowserError("Duplicate service ID.")
        ids.add(target["id"])
        references = target["operationArtifacts"] + [
            target[key]
            for key in (
                "schemaArtifact",
                "sourceSchemaArtifact",
                "compiledOperationsArtifact",
            )
            if target.get(key)
        ]
        if any(reference not in artifacts for reference in references):
            raise BrowserError("A service references a missing artifact.")


def _validate_provenance(artifacts: dict[str, dict[str, Any]]) -> None:
    """Require each document's sources to exist and forbid circular references.

    Args:
        artifacts: Stored documents keyed by verified ID, with their source ID lists.

    Raises:
        BrowserError: A source document is missing or depends on itself through a chain.
    """
    for item in artifacts.values():
        if any(reference not in artifacts for reference in item["provenance"]["derivedFrom"]):
            raise BrowserError("An artifact references missing source evidence.")
    complete: set[str] = set()
    active: set[str] = set()

    def visit(identifier: str) -> None:
        """Check one document's stored sources, marking it complete after each source passes.

        Args:
            identifier: ID of the current document in the source chain.
        """
        if identifier in active:
            raise BrowserError("Artifact provenance contains a cycle.")
        if identifier in complete:
            return
        active.add(identifier)
        for parent in artifacts[identifier]["provenance"]["derivedFrom"]:
            visit(parent)
        active.remove(identifier)
        complete.add(identifier)

    for identifier in artifacts:
        visit(identifier)
