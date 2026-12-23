"""Validate the public versioned format, hashes and evidence references."""

import json
from functools import cache

from jsonschema import Draft202012Validator, FormatChecker

from ..browser import BrowserError
from .wire_format import MAX_ARTIFACT_BYTES, MAX_MANIFEST_BYTES, SCHEMA_PATH, VERSION, encoded, endpoint_url, sha256


@cache
def manifest_schema():
    """Load and cache the bundled version 1 JSON Schema."""
    return json.loads(SCHEMA_PATH.read_text())


@cache
def record_validator(pointer):
    """Build a cached validator for a schema fragment with access to shared definitions."""
    schema = manifest_schema()
    definition = schema
    for part in pointer.removeprefix("#/").split("/"):
        definition = definition[part]
    return Draft202012Validator(
        {"$ref": "#/$defs/record", "$defs": {**schema["$defs"], "record": definition}},
        format_checker=FormatChecker(),
    )


def validate_record(pointer, value):
    """Reject a record that does not satisfy the selected version 1 schema fragment."""
    if next(record_validator(pointer).iter_errors(value), None):
        raise BrowserError("Invalid manifest record; check the version 1 format.")


def validate_manifest_json(
    value: object,
    *,
    version: int = VERSION,
    max_manifest_bytes: int = MAX_MANIFEST_BYTES,
    max_artifact_bytes: int = MAX_ARTIFACT_BYTES,
) -> None:
    """Reject decoded JSON that fails the manifest schema or consistency checks.

    Args:
        value: Decoded JSON to validate before constructing a Manifest.
        version: Required manifest format version.
        max_manifest_bytes: Maximum size of the complete canonical JSON.
        max_artifact_bytes: Maximum UTF-8 size of a stored document's content.

    Raises:
        BrowserError: The manifest has invalid fields, hashes, sizes or references.
    """
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != version:
        raise BrowserError(f"Unsupported discovery manifest version; expected version {version}.")
    schema = manifest_schema()
    if next(
        Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(value),
        None,
    ):
        raise BrowserError("Invalid discovery manifest. Check discovery-manifest-v1.schema.json.")
    if len(encoded(value).encode()) > max_manifest_bytes:
        raise BrowserError(f"Discovery manifest exceeds the {max_manifest_bytes:,}-byte limit.")
    artifacts = {}
    for item in value["artifacts"]:
        if item["id"] in artifacts or len(item["content"].encode()) > max_artifact_bytes:
            raise BrowserError(f"Duplicate artifact ID or artifact larger than {max_artifact_bytes:,} bytes.")
        if sha256(item["content"]) != item["sha256"]:
            raise BrowserError("Artifact hash mismatch; no generation was performed.")
        artifacts[item["id"]] = item
    har_ids = {identifier for identifier, document in artifacts.items() if document["kind"] == "har"}
    ids = set()
    for target in value["services"]:
        if endpoint_url(target["endpoint"]) != target["endpoint"]:
            raise BrowserError("Service endpoints must be canonical HTTPS URLs with '/' for an empty path and no default :443 port.")
        if target["id"] in ids:
            raise BrowserError("Duplicate service ID.")
        ids.add(target["id"])
        for exchange in target.get("exchanges", ()):
            if not har_ids.issuperset(exchange["sourceArtifacts"]):
                raise BrowserError("An exchange must reference existing HAR artifacts.")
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
    for item in artifacts.values():
        if any(reference not in artifacts for reference in item["provenance"]["derivedFrom"]):
            raise BrowserError("An artifact references missing source evidence.")
    complete, active = set(), set()

    def visit(identifier: str) -> None:
        """Walk source references once and reject cycles.

        Args:
            identifier: ID of the document whose references need checking.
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
