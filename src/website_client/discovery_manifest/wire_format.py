"""Version 1 manifest constants, canonical JSON, hashes and HTTPS endpoints."""

import hashlib
import json
from pathlib import Path
from typing import NotRequired, TypeAlias, TypedDict
from urllib.parse import urlsplit, urlunsplit

from ..browser import BrowserError, origin

FORMAT = "website-client-discovery"
VERSION = 1
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
PRODUCER = {"name": "website-client", "version": "0.1.0"}
SCHEMA_PATH = Path(__file__).parent.parent / "schemas" / "discovery-manifest-v1.schema.json"


JSONValue: TypeAlias = None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]


class ProducerJSON(TypedDict):
    name: str
    version: str


class ProvenanceJSON(TypedDict):
    source: str
    locations: list[str]
    derivedFrom: list[str]
    producers: list[ProducerJSON]


class ArtifactJSON(TypedDict):
    id: str
    name: str
    kind: str
    content: str
    sha256: str
    provenance: ProvenanceJSON


class ExchangeJSON(TypedDict):
    id: str
    sourceArtifacts: list[str]


class ServiceJSON(TypedDict):
    exchanges: NotRequired[list[ExchangeJSON]]
    id: str
    protocol: str
    endpoint: str
    schemaArtifact: str | None
    operationArtifacts: list[str]
    confidence: str
    status: NotRequired[str]
    issues: NotRequired[list[str]]
    operationNames: NotRequired[list[str]]
    sourceSchemaArtifact: NotRequired[str]
    compiledOperationsArtifact: NotRequired[str]


class SourceManifestJSON(TypedDict):
    sha256: str
    producer: ProducerJSON
    createdAt: str


class NormalizationJSON(TypedDict):
    policyVersion: int
    unassignedArtifacts: list[str]
    notes: list[str]


class ManifestJSON(TypedDict):
    """The dictionary returned by serializing a validated version 1 manifest."""

    format: str
    version: int
    stage: str
    producer: ProducerJSON
    createdAt: str
    artifacts: list[ArtifactJSON]
    services: list[ServiceJSON]
    sourceBundles: NotRequired[list[SourceManifestJSON]]
    normalization: NotRequired[NormalizationJSON]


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
