"""Review a private, self-contained discovery manifest before any publication."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import cast

from .browser import BrowserError
from .definitions import openapi_document
from .discovery_manifest import endpoint_url
from .discovery_manifest.records import Artifact, Manifest, Service
from .discovery_manifest.transport import reject_constant, unique_object
from .discovery_manifest.wire_format import MAX_MANIFEST_BYTES, PRODUCER, ArtifactJSON, JSONValue, ManifestJSON, ProducerJSON, ServiceJSON
from .private_fields import private_field


@dataclass(frozen=True, slots=True)
class ExportReview:
    """Keep only a fixed finding or the digest of a reviewed in-memory candidate.

    This local decision is not a signature. Never accept a decision supplied by
    the candidate or deserialize one from an untrusted publisher.
    """

    finding: str | None
    _digest: bytes | None = field(repr=False)

    def __post_init__(self) -> None:
        """Reject inconsistent decisions or arbitrary diagnostic text with ValueError."""
        if self.finding is None:
            if type(self._digest) is not bytes or len(self._digest) != hashlib.sha256().digest_size:
                raise ValueError("Approval requires a complete digest.")
            return
        if self._digest is not None or self.finding not in {
            "Unsupported public vocabulary.",
            "Unsupported export name or input.",
            "Private or unresolved export content.",
            "Invalid or unsupported export content.",
        }:
            raise ValueError("Invalid review finding.")

    @property
    def approved(self) -> bool:
        """Return whether review resolved every field and bound the candidate."""
        return self.finding is None and self._digest is not None

    def matches(self, filename: str, content: bytes) -> bool:
        """Return whether approval covers this exact name and byte sequence.

        Args:
            filename: Proposed export basename.
            content: Complete serialized manifest, including all attachments.
        """
        return self.approved and filename == "manifest.json" and type(content) is bytes and self._digest == hashlib.sha256(content).digest()


def review_export(
    filename: str,
    content: bytes,
    *,
    public_text: frozenset[str] = frozenset(),
    max_manifest_bytes: int = MAX_MANIFEST_BYTES,
) -> ExportReview:
    """Review one manifest without writing, logging or changing the input.

    Args:
        filename: Only the portable handoff name, manifest.json, is supported.
        content: Exact UTF-8 bytes intended for export.
        public_text: Independently established public names, URLs, documentation
            and JSON vocabulary. Never derive this set from the candidate.
        max_manifest_bytes: Input size limit before decoding.

    Returns:
        A local decision bound to the original bytes or a fixed, value-free
        finding. Unknown fields and unsupported document formats stay private.
    """
    if type(public_text) is not frozenset or not all(type(word) is str for word in public_text):
        return ExportReview("Unsupported public vocabulary.", None)
    if filename != "manifest.json" or type(content) is not bytes or len(content) > max_manifest_bytes:
        return ExportReview("Unsupported export name or input.", None)

    try:
        document = _decode_object(content.decode("utf-8"))
        Manifest.from_dict(document)
        if not _public_manifest(cast(ManifestJSON, document), public_text):
            return ExportReview("Private or unresolved export content.", None)
    except (BrowserError, ValueError, TypeError, OverflowError, RecursionError):
        return ExportReview("Invalid or unsupported export content.", None)
    return ExportReview(None, hashlib.sha256(content).digest())


def _decode_object(text: str) -> dict[str, JSONValue]:
    """Decode one JSON object, rejecting duplicate names and ambiguous values.

    Args:
        text: Manifest or embedded document text.

    Returns:
        The original members, including any fields absent from typed records.
        Invalid or non-object JSON raises ValueError.
    """
    value = json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object.")
    return value


def _public_manifest(document: ManifestJSON, public_text: frozenset[str]) -> bool:
    """Check every original record after schema, digest and reference validation.

    Args:
        document: Original members, including fields added by newer schema revisions.
        public_text: Trusted vocabulary for free-form content.

    Returns:
        False for any unreviewed field, unsupported attachment or empty export.
    """
    supported = {"format", "version", "stage", "createdAt", "producer", "artifacts", "services", "sourceBundles", "normalization"}
    if not document.keys() <= supported or not _bounded_timestamp(document["createdAt"]):
        return False
    if not _public_producer(document["producer"], public_text):
        return False

    artifacts = document["artifacts"]
    if not artifacts or not all(_public_artifact(item, public_text) for item in artifacts):
        return False
    if not all(_public_service(item, public_text) for item in document["services"]):
        return False

    for source in document.get("sourceBundles", []):
        if source.keys() != {"createdAt", "sha256", "producer"} or not _bounded_timestamp(source["createdAt"]):
            return False
        if source["sha256"] not in public_text or not _public_producer(source["producer"], public_text):
            return False
    normalization = document.get("normalization")
    if normalization is None:
        return True
    if normalization.keys() != {"policyVersion", "unassignedArtifacts", "notes"}:
        return False
    return not normalization["unassignedArtifacts"] and set(normalization["notes"]) <= public_text


def _bounded_timestamp(value: str) -> bool:
    """Limit schema-validated timestamps to the generator's UTC precision.

    Args:
        value: Creation time from a manifest or source reference.

    Returns:
        True for UTC timestamps with at most six fractional digits.
    """
    return re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value) is not None


def _public_producer(producer: ProducerJSON, public_text: frozenset[str], *, default: dict[str, str] = PRODUCER) -> bool:
    """Return whether a producer matches the generator or a known public tool.

    Args:
        producer: Tool name and version from any provenance record.
        public_text: Public tool names and versions.
        default: Generator identity from the manifest format.
    """
    return producer == default or (producer.keys() == default.keys() and set(producer.values()) <= public_text)


def _public_artifact(item: ArtifactJSON, public_text: frozenset[str]) -> bool:
    """Check one embedded document even when no service references it.

    Args:
        item: Decoded, integrity-checked artifact including all provenance.
        public_text: Trusted document vocabulary and source locations.

    Returns:
        True for a recognized JSON document with public metadata and content.
    """
    if item.keys() != {"name", "kind", "content", "id", "sha256", "provenance"}:
        return False
    name, kind, content = item["name"], item["kind"], item["content"]
    provenance = item["provenance"]
    if provenance.keys() != {"source", "locations", "producers", "derivedFrom"}:
        return False
    if name not in public_text or kind not in {"openapi", "har", "report"}:
        return False
    if item["id"] != Artifact.create(name, kind, content, provenance["source"]).id:
        return False
    if not all(location in public_text and endpoint_url(location) == location for location in provenance["locations"]):
        return False
    if not all(_public_producer(tool, public_text) for tool in provenance["producers"]):
        return False

    # The document kind determines where public text may appear.
    document = _decode_object(content)
    if kind == "openapi":
        openapi_document(document)
        return _public_openapi(document, public_text)
    if kind == "har":
        return _public_archive(document, public_text)
    return _public_report(document, public_text)


def _public_archive(document: dict[str, JSONValue], public_text: frozenset[str]) -> bool:
    """Return whether a HAR has only an empty traffic list and public documentation.

    Args:
        document: Decoded HTTP archive. A missing or malformed log stays private.
        public_text: Independently vetted keys and documentation.
    """
    # Only the log can contain archive metadata. Extra top-level data is unresolved.
    if document.keys() != {"log"} or "log" not in public_text:
        return False
    log = document["log"]
    if not isinstance(log, dict):
        return False

    # Check the traffic list independently of the words inside each exchange.
    empty_traffic = log.get("entries") == [] and "entries" in public_text
    if not empty_traffic:
        return False
    metadata = {key: value for key, value in log.items() if key != "entries"}
    return _public_report(metadata, public_text)


def _public_report(document: dict[str, JSONValue], public_text: frozenset[str]) -> bool:
    """Return whether an empty report or every supported documentation field is public.

    Args:
        document: Report or archive metadata. Unrecognized structures stay private.
        public_text: Vetted names and text, never permission to export an account record.
    """
    # A field name and a sample can both be public words in unrelated documentation.
    documentation_fields = {"summary", "description", "title", "version"}
    for key, value in document.items():
        if key not in public_text:
            return False
        if key == "unresolvedUrls" and value == []:
            continue
        is_documentation = key in documentation_fields and isinstance(value, str)
        if not is_documentation or value not in public_text:
            return False
    return True


def _public_service(item: ServiceJSON, public_text: frozenset[str]) -> bool:
    """Return whether service metadata and operation names are public.

    Args:
        item: Validated service whose references already resolve to reviewed artifacts.
        public_text: Trusted API URLs and operation names.
    """
    supported = {
        "id",
        "endpoint",
        "protocol",
        "schemaArtifact",
        "operationArtifacts",
        "confidence",
        "sourceSchemaArtifact",
        "compiledOperationsArtifact",
        "status",
        "issues",
        "operationNames",
        "exchanges",
    }
    # Exchange IDs and source references cannot be verified without reviewing the corresponding HAR entries.
    if not item.keys() <= supported or item.get("exchanges", []):
        return False
    endpoint = item["endpoint"]
    if endpoint not in public_text or item["id"] != Service.create(item["protocol"], endpoint).id:
        return False
    if item.get("status", "ready") != "ready" or item.get("issues", []):
        return False
    return set(item.get("operationNames", [])) <= public_text


def _public_openapi(value: JSONValue, public_text: frozenset[str], *, path: tuple[str, ...] = ()) -> bool:
    """Return whether every key and value in a validated OpenAPI definition is public.

    Args:
        value: Definition or nested member. Empty objects and arrays contain no samples.
        public_text: Independently vetted documentation, field names and schema terms.
        path: Enclosing JSON names. The default empty tuple starts at the document root.
    """
    # A schema can declare properties without explicitly setting its type to object.
    if isinstance(value, dict):
        declaration_map = path[-1:] == ("properties",) or path in {("components", "schemas"), ("components", "parameters")}
        members = value.items()
        public_members = (_public_member(key, member, public_text, path=path, declaration_map=declaration_map) for key, member in members)
        return all(public_members)
    if isinstance(value, list):
        public_items = (_public_openapi(item, public_text, path=path) for item in value)
        return all(public_items)

    # Numeric samples stay private. Booleans include schema flags such as required.
    if isinstance(value, str):
        return value in public_text
    return value is None or isinstance(value, bool)


def _public_member(key: str, member: JSONValue, public_text: frozenset[str], *, path: tuple[str, ...], declaration_map: bool) -> bool:
    """Return whether a named OpenAPI member and its descendants can be shared.

    Args:
        key: Exact wire name or document keyword.
        member: Value associated with the name.
        public_text: Independently vetted names and documentation.
        path: Names leading to the containing object, empty at the root.
        declaration_map: Whether the parent maps wire or component names to declarations.
    """
    # A declared wire name such as password does not supply a credential.
    if key not in public_text:
        return False
    member_path = (*path, key)
    if declaration_map:
        if not isinstance(member, dict):
            return False
        return _public_openapi(member, public_text, path=member_path)

    # Extensions can carry arbitrary data outside the validated schema vocabulary.
    unsupported_member = key.casefold().startswith("x-") or _unverified_evidence(key, member)
    if unsupported_member:
        return False
    contains_sample = _sample_field(key) and member is not None
    if contains_sample:
        return False
    return _public_openapi(member, public_text, path=member_path)


def _unverified_evidence(key: str, member: JSONValue) -> bool:
    """Reject traffic or unresolved references even inside a mislabeled document.

    Args:
        key: Original JSON member name.
        member: Associated record or collection.

    Returns:
        True for an exchange identity or a populated or malformed evidence list.
    """
    if key.casefold() == "_exchangeid":
        return True
    return key.casefold() in {"entries", "exchanges", "sourceartifacts", "unresolvedurls"} and member != []


def _sample_field(key: str) -> bool:
    """Identify sample containers and credential values outside field declarations.

    Args:
        key: Original JSON member name.

    Returns:
        True if a populated member must remain private even for public vocabulary.
    """
    # A shared schema can constrain credentials through a reference from another field.
    value_keywords = {"example", "examples", "default", "enum", "const", "pattern", "value"}
    return key.casefold() in value_keywords or private_field(key)
