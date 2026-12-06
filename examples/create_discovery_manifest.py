"""Create a portable discovery manifest from existing API definitions.

This independent example shows how another tool can supply definitions to
website-client normalize/generate without importing the generator. It reads
local definition files, writes JSON to stdout and makes no network requests.
Run with --help for inputs; use python -S to disable third-party site packages.
"""

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlsplit, urlunsplit

SERVICE_ID_HEX_CHARACTERS = 16


class DefinitionEntry(TypedDict):
    """A local API definition embedded in the manifest with its source."""

    id: str
    name: str
    kind: str
    content: str
    sha256: str
    provenance: dict[str, object]


def main(*, service_id_hex_characters: int = SERVICE_ID_HEX_CHARACTERS) -> None:
    """Read local API definitions and print one manifest to stdout.

    Args:
        service_id_hex_characters: Number of digest characters in the service ID.
            Use the default for manifests that must merge with generator output.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protocol", choices=["openapi", "graphql"], required=True)
    parser.add_argument("--schema", type=Path, required=True)
    parser.add_argument("--operations", type=Path)
    parser.add_argument("--endpoint", required=True)
    options = parser.parse_args()
    endpoint = _parse_endpoint(options.endpoint, parser)
    producer = {"name": "standalone-example-producer", "version": "1"}
    schema_kind = "openapi" if options.protocol == "openapi" else "graphql-schema"
    schema = _definition_entry("producer-schema.txt", schema_kind, options.schema, endpoint, producer)
    definitions = [schema]
    operation_ids = []
    if options.operations:
        operations = _definition_entry("producer-operations.graphql", "graphql-operations", options.operations, endpoint, producer)
        definitions.append(operations)
        operation_ids.append(operations["id"])

    service_hash = digest(options.protocol + "\0" + endpoint)
    manifest = {
        "format": "website-client-discovery",
        "version": 1,
        "stage": "discovery",
        "producer": producer,
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "artifacts": definitions,
        "services": [
            {
                "id": "service-" + service_hash[:service_id_hex_characters],
                "protocol": options.protocol,
                "endpoint": endpoint,
                "schemaArtifact": schema["id"],
                "operationArtifacts": operation_ids,
                "confidence": "external",
            }
        ],
    }
    print(json.dumps(manifest, sort_keys=True, indent=2, ensure_ascii=False))


def _parse_endpoint(address: str, parser: argparse.ArgumentParser) -> str:
    """Return the canonical HTTPS API endpoint or report a command error.

    Args:
        address: API URL supplied on the command line.
        parser: Parser used to report an invalid endpoint and exit.
    """
    parsed = urlsplit(address)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        parser.error("Use an HTTPS endpoint without credentials, query or fragment.")
    authority = parsed.hostname.lower()
    if ":" in authority:
        authority = "[" + authority + "]"
    if parsed.port and parsed.port != 443:
        authority += ":" + str(parsed.port)
    return urlunsplit(("https", authority, parsed.path or "/", "", ""))


def _definition_entry(name: str, kind: str, path: Path, endpoint: str, producer: dict[str, str]) -> DefinitionEntry:
    """Read a file and return a manifest document with its hashes and source.

    Args:
        name: Document name to store in the manifest.
        kind: Manifest document kind, such as `graphql-schema`.
        path: Local UTF-8 file to read.
        endpoint: HTTPS API that uses the definition.
        producer: Program name and version that supplied the definition.

    Raises:
        OSError: The file could not be read.
        UnicodeError: The file is not valid UTF-8.
    """
    content = path.read_text(encoding="utf-8")
    return {
        "id": "artifact-" + digest(kind + "\0" + name + "\0" + content),
        "name": name,
        "kind": kind,
        "content": content,
        "sha256": digest(content),
        "provenance": {
            "source": "external",
            "locations": [endpoint],
            "derivedFrom": [],
            "producers": [producer],
        },
    }


def digest(value: str) -> str:
    """Return the SHA-256 hex digest of the UTF-8 text.

    Args:
        value: Document content or an identity string to hash.
    """
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


if __name__ == "__main__":
    main()
