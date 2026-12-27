"""Review a private, self-contained discovery manifest before any publication."""

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import cast
from urllib.parse import unquote

from .browser import BrowserError
from .definitions import openapi_document
from .discovery_manifest import endpoint_url
from .discovery_manifest.records import Artifact, Manifest, Service
from .discovery_manifest.transport import reject_constant, unique_object
from .discovery_manifest.wire_format import (
    MAX_MANIFEST_BYTES,
    PRODUCER,
    ArtifactJSON,
    JSONValue,
    ManifestJSON,
    NormalizationJSON,
    ProducerJSON,
    ProvenanceJSON,
    ServiceJSON,
    SourceManifestJSON,
)
from .private_fields import private_field


class _Finding(StrEnum):
    """Keep all public refusal messages independent of candidate content."""

    VOCABULARY = "Unsupported public vocabulary."
    INPUT = "Unsupported export name or input."
    PRIVATE = "Private or unresolved export content."
    INVALID = "Invalid or unsupported export content."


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
        # Approval retains only a digest. A refusal must never carry candidate data.
        if self.finding is None:
            digest_size = hashlib.sha256().digest_size
            complete_digest = type(self._digest) is bytes and len(self._digest) == digest_size
            if not complete_digest:
                raise ValueError("Approval requires a complete digest.")
            return

        # Restrict diagnostics even when a caller constructs the record directly.
        allowed_findings = (finding.value for finding in _Finding)
        valid_refusal = self._digest is None and self.finding in allowed_findings
        if not valid_refusal:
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
        # Compare the original bytes, including whitespace and key order.
        can_compare = self.approved and _supported_candidate(filename, content)
        if not can_compare:
            return False
        candidate_digest = hashlib.sha256(content).digest()
        return candidate_digest == self._digest


def _supported_candidate(filename: str, content: bytes) -> bool:
    """Return whether a candidate has the one supported name and immutable content.

    Args:
        filename: Proposed basename. Only manifest.json is supported.
        content: Serialized bytes. An empty input still needs manifest validation.
    """
    return filename == "manifest.json" and type(content) is bytes


def review_export(
    filename: str,
    content: bytes,
    *,
    public_text: frozenset[str] = frozenset(),
    max_manifest_bytes: int = MAX_MANIFEST_BYTES,
) -> ExportReview:
    """Review one manifest without writing, logging or changing the input.

    Non-schema Reference Objects must reach a named component of the same kind.
    Path Items may also target endpoint paths and webhooks. Other inline targets,
    including individual operation responses, remain private. Schema references
    may target named component schemas and supported subschemas within them.

    Args:
        filename: Only the portable handoff name, manifest.json, is supported.
        content: Exact UTF-8 bytes intended for export.
        public_text: Independently established public names, URLs, documentation
            and JSON vocabulary. The empty default trusts no filenames. Never
            derive this set from the candidate.
        max_manifest_bytes: Maximum encoded size in bytes. Defaults to the version 1 limit.
            A smaller limit restricts review. A larger one cannot relax format validation.

    Returns:
        A local decision bound to the original bytes or a fixed, value-free
        finding. Unknown fields and unsupported document formats stay private.
    """
    # Validate independent inputs before decoding untrusted bytes.
    if not _valid_vocabulary(public_text):
        return ExportReview(_Finding.VOCABULARY.value, None)
    supported_input = _supported_candidate(filename, content) and len(content) <= max_manifest_bytes
    if not supported_input:
        return ExportReview(_Finding.INPUT.value, None)

    # Parser diagnostics can include private data. Only fixed findings leave review.
    try:
        document = _validated_manifest(content)
        is_public = _public_manifest(document, public_text)
    except (BrowserError, ValueError, TypeError, OverflowError, RecursionError):
        return ExportReview(_Finding.INVALID.value, None)
    if not is_public:
        return ExportReview(_Finding.PRIVATE.value, None)

    # A reformatted or renamed copy needs its own decision.
    return ExportReview(None, hashlib.sha256(content).digest())


def _valid_vocabulary(public_text: frozenset[str]) -> bool:
    """Return whether the vocabulary is an immutable set of plain strings.

    Args:
        public_text: Independently trusted terms. An empty set is valid.
    """
    if type(public_text) is not frozenset:
        return False
    plain_strings = (type(term) is str for term in public_text)
    return all(plain_strings)


def _validated_manifest(content: bytes) -> ManifestJSON:
    """Return original JSON fields after checking record types, hashes and references.

    Args:
        content: UTF-8 manifest bytes. Invalid JSON or records raise ValueError
            or BrowserError. Deeply nested data can raise RecursionError.
    """
    # Re-serializing typed records could hide fields introduced by a newer schema.
    document = _decode_object(content.decode("utf-8"))
    Manifest.from_dict(document)
    return cast(ManifestJSON, document)


def _decode_object(text: str) -> dict[str, JSONValue]:
    """Decode one JSON object, rejecting duplicate names and ambiguous values.

    Args:
        text: Manifest or embedded document text.

    Returns:
        The original members, including any fields absent from typed records.
        An empty object returns an empty dictionary. Invalid JSON, duplicate
        names and non-object roots raise ValueError. Excessive nesting can raise RecursionError.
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
    # Review top-level fields separately so new fields require an explicit policy.
    supported = {"format", "version", "stage", "createdAt", "producer", "artifacts", "services", "sourceBundles", "normalization"}
    known_manifest = document.keys() <= supported and _bounded_timestamp(document["createdAt"])
    if not known_manifest:
        return False
    if not _public_producer(document["producer"], public_text):
        return False

    # Include files that no service selected for generation.
    artifacts = document["artifacts"]
    public_files = (_public_artifact(item, public_text) for item in artifacts)
    complete_files = bool(artifacts) and all(public_files)
    if not complete_files:
        return False

    # Every service and every contributing capture must pass independently.
    services = document["services"]
    public_services = (_public_service(item, public_text) for item in services)
    if not all(public_services):
        return False
    sources = document.get("sourceBundles", [])
    public_sources = (_public_source(source, public_text) for source in sources)
    if not all(public_sources):
        return False

    # Normalization can add notes that did not appear in the original documents.
    return _public_normalization(document.get("normalization"), public_text)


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
    if producer == default:
        return True
    expected_fields = producer.keys() == default.keys()
    public_terms = (term in public_text for term in producer.values())
    return expected_fields and all(public_terms)


def _public_artifact(item: ArtifactJSON, public_text: frozenset[str]) -> bool:
    """Check one embedded document even when no service references it.

    Args:
        item: Decoded, integrity-checked artifact including all provenance.
        public_text: Trusted document vocabulary and source locations.

    Returns:
        True for a recognized JSON document with public metadata and content.
        Malformed content or source URLs can raise ValueError or BrowserError.
    """
    # Reject unknown metadata before opening the embedded document.
    expected_fields = {"name", "kind", "content", "id", "sha256", "provenance"}
    if item.keys() != expected_fields:
        return False
    name, kind, content = item["name"], item["kind"], item["content"]
    known_file = name in public_text and kind in {"openapi", "har", "report"}
    if not known_file:
        return False
    if not _public_provenance(item["provenance"], public_text):
        return False

    # A free-form ID could contain private information even with a valid checksum.
    expected_id = Artifact.create(name, kind, content, item["provenance"]["source"]).id
    if item["id"] != expected_id:
        return False

    # The document kind determines where public text may appear.
    document = _decode_object(content)
    if kind == "openapi":
        openapi_document(document)
        targets = _resolved_component_references(document)
        return _public_openapi(document, public_text, targets=targets)
    if kind == "har":
        return _public_archive(document, public_text)
    return _public_report(document, public_text)


def _public_provenance(provenance: ProvenanceJSON, public_text: frozenset[str]) -> bool:
    """Return whether source locations and tools are public, including empty lists.

    Args:
        provenance: Source details with validated parent references. Malformed
            URLs can raise BrowserError or ValueError.
        public_text: Independently trusted tool names, versions and canonical URLs.
    """
    # Parent IDs already resolve to files whose identities are recomputed.
    if provenance.keys() != {"source", "locations", "producers", "derivedFrom"}:
        return False

    # A public URL cannot authorize a different spelling or a query value.
    locations = provenance["locations"]
    public_locations = (location in public_text and endpoint_url(location) == location for location in locations)
    if not all(public_locations):
        return False
    tools = provenance["producers"]
    public_tools = (_public_producer(tool, public_text) for tool in tools)
    return all(public_tools)


class _Section(StrEnum):
    """Distinguish declaration names from the keywords inside each declaration."""

    DOCUMENT = "document"
    COMPONENTS = "components"
    SCHEMA_NAMES = "schema names"
    SECURITY_SCHEME_NAMES = "security scheme names"
    SECURITY_SCHEME = "security scheme"
    FLOWS = "OAuth flows"
    FLOW = "OAuth flow"
    SCOPE_DESCRIPTIONS = "scope descriptions"
    PATHS = "paths"
    PATH_ITEM_NAMES = "reusable path items"
    PATH_ITEM = "path item"
    OPERATION = "operation"
    RESPONSES = "operation responses"
    PARAMETER_NAMES = "named parameters"
    PARAMETER = "parameter"
    HEADER_NAMES = "named headers"
    HEADER = "header"
    BODY_NAMES = "request body names"
    BODY = "request body"
    MEDIA_NAMES = "media types"
    MEDIA = "media type"
    ENCODING_NAMES = "encoded property names"
    ENCODING = "encoding"
    RESPONSE_NAMES = "reusable responses"
    RESPONSE = "response"
    CALLBACK_NAMES = "named callbacks"
    CALLBACK = "callback expressions"
    SECURITY = "security requirement"
    SCHEMA = "schema"
    OTHER = "other"


_COMPONENT_COLLECTIONS = {
    _Section.PARAMETER: "parameters",
    _Section.HEADER: "headers",
    _Section.RESPONSE: "responses",
    _Section.BODY: "requestBodies",
    _Section.SECURITY_SCHEME: "securitySchemes",
    _Section.CALLBACK: "callbacks",
}
_SINGLE_SUBSCHEMAS = frozenset({"items", "additionalProperties", "not", "contains", "if", "then", "else"})
_SUBSCHEMA_ARRAYS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_OPERATION_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})


def _resolved_component_references(
    document: dict[str, JSONValue], *, component_collections: dict[_Section, str] = _COMPONENT_COLLECTIONS
) -> dict[_Section, frozenset[str]]:
    """Return reachable local pointers by expected OpenAPI object type.

    Each type maps to an empty set when no supported declaration is reachable.

    Args:
        document: Validated OpenAPI definition, possibly without reusable components.
        component_collections: Collection names by reference type. Defaults to supported non-schema components.
    """
    # Resolve each collection separately so references cannot change declaration type.
    components = document.get("components")
    collections = components if isinstance(components, dict) else {}
    targets = {}
    for section, name in component_collections.items():
        declarations = _named_declarations(f"#/components/{name}", collections.get(name))
        targets[section] = _reachable_pointers(declarations)

    # A Path Item can refer between reusable declarations, endpoint paths and webhooks.
    path_items = _named_declarations("#/components/pathItems", collections.get("pathItems"))
    path_items.update(_named_declarations("#/paths", document.get("paths")))
    path_items.update(_named_declarations("#/webhooks", document.get("webhooks")))
    targets[_Section.PATH_ITEM] = _reachable_pointers(path_items)
    # Structural recursion reaches a schema object without following its child references.
    schemas = _component_schema_declarations(collections.get("schemas"))
    targets[_Section.SCHEMA] = _reachable_pointers(schemas)
    return targets


def _named_declarations(prefix: str, collection: JSONValue) -> dict[str, dict[str, JSONValue]]:
    """Index object declarations by their local JSON pointers.

    Args:
        prefix: Local pointer to the enclosing declaration map.
        collection: Map of names to declarations, or null when absent.
    """
    if not isinstance(collection, dict):
        return {}

    # Escape JSON Pointer separators in names, including slashes in endpoint paths.
    declarations = {}
    for name, value in collection.items():
        if isinstance(value, dict):
            declarations[_child_pointer(prefix, name)] = value
    return declarations


def _component_schema_declarations(schemas: JSONValue) -> dict[str, dict[str, JSONValue]]:
    """Map supported schema pointers to their object declarations without following references.

    Boolean schemas map to empty objects because they terminate reference lookup.
    Missing collections and collections without supported schemas produce an empty index.

    Args:
        schemas: Named component schemas, or null when absent. Boolean schemas
            are concrete targets with no reference or child schemas.
    """
    if not isinstance(schemas, dict):
        return {}

    # Only schema-valued positions may serve as targets, even if other fields contain objects.
    pending = [(_child_pointer("#/components/schemas", name), schema) for name, schema in schemas.items()]
    declarations = {}
    while pending:
        pointer, schema = pending.pop()
        if isinstance(schema, bool):
            declarations[pointer] = {}
        elif isinstance(schema, dict):
            declarations[pointer] = schema
            pending.extend(_child_schemas(pointer, schema))
    return declarations


def _child_schemas(
    pointer: str, schema: dict[str, JSONValue], *, single_keywords: frozenset[str] = _SINGLE_SUBSCHEMAS, array_keywords: frozenset[str] = _SUBSCHEMA_ARRAYS
) -> Iterator[tuple[str, JSONValue]]:
    """Yield direct subschema pointers and values in supported schema keywords.

    Args:
        pointer: Local JSON pointer to the parent schema.
        schema: Parent schema object, possibly empty.
        single_keywords: Keywords holding one schema. Defaults to supported single-schema keywords.
        array_keywords: Keywords holding ordered schemas. Defaults to supported schema arrays.
    """
    # Names and array indices identify children inside their respective containers.
    for keyword, value in schema.items():
        location = _child_pointer(pointer, keyword)
        if keyword in single_keywords:
            yield location, value
        named_properties = keyword == "properties" and isinstance(value, dict)
        if named_properties:
            yield from ((_child_pointer(location, name), child) for name, child in value.items())
        schema_array = keyword in array_keywords and isinstance(value, list)
        if schema_array:
            yield from ((f"{location}/{index}", child) for index, child in enumerate(value))


def _child_pointer(parent: str, name: str) -> str:
    """Return a local JSON pointer to an object member.

    Args:
        parent: Pointer to the containing object.
        name: Exact member name, including any literal tilde or slash.
    """
    token = name.replace("~", "~0").replace("/", "~1")
    return f"{parent}/{token}"


def _reachable_pointers(declarations: dict[str, dict[str, JSONValue]]) -> frozenset[str]:
    """Return local pointers whose aliases reach a concrete declaration.

    Args:
        declarations: Pointer-indexed objects of one expected type, possibly empty.
    """
    # Start with concrete declarations and trace their incoming aliases.
    resolved: set[str] = set()
    aliases: dict[str, list[str]] = {}
    for pointer, declaration in declarations.items():
        if "$ref" not in declaration:
            resolved.add(pointer)
            continue
        target = declaration["$ref"]
        if isinstance(target, str):
            aliases.setdefault(unquote(target, errors="strict"), []).append(pointer)

    # Missing targets and cycles are unreachable from a concrete declaration.
    pending = list(resolved)
    while pending:
        target = pending.pop()
        dependents = aliases.get(target, [])
        resolved.update(dependents)
        pending.extend(dependents)
    return frozenset(resolved)


def _public_openapi(value: JSONValue, public_text: frozenset[str], *, targets: dict[_Section, frozenset[str]], section: _Section = _Section.DOCUMENT) -> bool:
    """Return whether every key and value in a validated OpenAPI definition is public.

    Args:
        value: Definition or nested member. Empty objects and arrays contain no samples.
        public_text: Independently vetted documentation, field names and schema terms.
        targets: Resolvable local pointers grouped by their expected declaration type.
        section: Role of the current value. Defaults to the root of the definition.
    """
    # A Reference Object permits documentation beside its pointer. Schema and
    # Path Item objects each define their own sibling keywords.
    reference_object_section = section in targets and section not in {_Section.PATH_ITEM, _Section.SCHEMA}
    is_reference = reference_object_section and isinstance(value, dict) and "$ref" in value
    if is_reference:
        return _public_reference(value, public_text, targets=targets[section])

    # Keep a schema's role across arrays of alternatives such as oneOf.
    if isinstance(value, dict):
        members = value.items()
        public_members = (_public_member(key, member, public_text, targets=targets, section=section) for key, member in members)
        return all(public_members)
    if isinstance(value, list):
        public_items = (_public_openapi(item, public_text, targets=targets, section=section) for item in value)
        return all(public_items)

    # Numeric samples stay private. Booleans include schema flags such as required.
    if isinstance(value, str):
        return value in public_text
    return value is None or isinstance(value, bool)


def _public_reference(reference: dict[str, JSONValue], public_text: frozenset[str], *, targets: frozenset[str]) -> bool:
    """Return whether a Reference Object contains only a vetted pointer and documentation.

    Args:
        reference: Object containing a local reference and optional summary or description.
        public_text: Independently vetted names, pointer strings and documentation.
        targets: Resolvable local pointers of the expected component type.
    """
    # Check the target before treating any siblings as documentation.
    target = reference["$ref"]
    if not isinstance(target, str):
        return False
    # Only lookup uses the decoded URI fragment. Vocabulary checks below use original text.
    resolves = unquote(target, errors="strict") in targets
    supported_keys = {"$ref", "summary", "description"}
    supported_reference = resolves and reference.keys() <= supported_keys
    if not supported_reference:
        return False
    public_fields = (key in public_text and isinstance(text, str) and text in public_text for key, text in reference.items())
    return all(public_fields)


def _public_member(key: str, member: JSONValue, public_text: frozenset[str], *, targets: dict[_Section, frozenset[str]], section: _Section) -> bool:
    """Return whether an OpenAPI member and its descendants can be shared.

    Args:
        key: Exact wire name or document keyword.
        member: Associated value, including an empty collection or null.
        public_text: Independently vetted names and documentation.
        targets: Resolvable local pointers grouped by their expected declaration type.
        section: Role of the containing object in the validated definition.
    """
    # The role of a declaration never depends on its spelling, even for a name like properties.
    if key not in public_text:
        return False
    declaration_maps = {
        _Section.SCHEMA_NAMES: _Section.SCHEMA,
        _Section.SECURITY_SCHEME_NAMES: _Section.SECURITY_SCHEME,
        _Section.PATHS: _Section.PATH_ITEM,
        _Section.PATH_ITEM_NAMES: _Section.PATH_ITEM,
        _Section.PARAMETER_NAMES: _Section.PARAMETER,
        _Section.HEADER_NAMES: _Section.HEADER,
        _Section.BODY_NAMES: _Section.BODY,
        _Section.MEDIA_NAMES: _Section.MEDIA,
        _Section.ENCODING_NAMES: _Section.ENCODING,
        _Section.RESPONSES: _Section.RESPONSE,
        _Section.RESPONSE_NAMES: _Section.RESPONSE,
        _Section.CALLBACK_NAMES: _Section.CALLBACK,
        _Section.CALLBACK: _Section.PATH_ITEM,
    }
    # OpenAPI validation already enforces the version-specific schema shape.
    boolean_schema = section is _Section.SCHEMA_NAMES and isinstance(member, bool)
    if boolean_schema:
        return True

    if section is _Section.SCOPE_DESCRIPTIONS:
        return isinstance(member, str) and member in public_text

    if section in declaration_maps:
        # The OpenAPI validator accepts arbitrary content keys. Check the media type and optional parameters of the vetted key.
        invalid_media_name = section is _Section.MEDIA_NAMES and not _supported_media_range(key)
        if invalid_media_name:
            return False

        # Paths, operation responses and callback expressions can also contain extensions.
        permits_extensions = section in {_Section.PATHS, _Section.RESPONSES, _Section.CALLBACK}
        extension = permits_extensions and key.casefold().startswith("x-")
        supported_declaration = isinstance(member, dict) and not extension
        if not supported_declaration:
            return False
        return _public_openapi(member, public_text, targets=targets, section=declaration_maps[section])

    # A security requirement maps a scheme name to scopes, never to a key value.
    if section is _Section.SECURITY:
        if not isinstance(member, list):
            return False
        public_scopes = (isinstance(scope, str) and scope in public_text for scope in member)
        return all(public_scopes)

    if section is _Section.FLOWS:
        flow_section = _member_section(section, key)
        if flow_section is not _Section.FLOW:
            return False
        return _public_openapi(member, public_text, targets=targets, section=flow_section)

    # Schema and Path Item references allow siblings. Review each sibling in its own role.
    has_local_pointer = section in {_Section.PATH_ITEM, _Section.SCHEMA} and key == "$ref"
    if has_local_pointer:
        return _public_reference({"$ref": member}, public_text, targets=targets[section])

    # Schema validation alone permits custom keywords and arbitrary extension data.
    if not _supported_keyword(key, member, section=section):
        return False
    child_section = _member_section(section, key)
    return _public_openapi(member, public_text, targets=targets, section=child_section)


def _supported_media_range(name: str) -> bool:
    """Return whether a vetted content key specifies a media type with optional parameters.

    Args:
        name: Exact OpenAPI content key. Empty names and malformed parameters fail review.
    """
    token = r"[\w!#$%&'*+.^`|~-]+"
    quoted_value = r'"(?:[ !#-\[\]-~]|\\[ -~])*"'
    parameter = rf"[ \t]*;[ \t]*{token}=(?:{token}|{quoted_value})"
    media_range = re.fullmatch(rf"{token}/{token}(?:{parameter})*", name, re.ASCII)
    return media_range is not None


def _supported_keyword(
    key: str,
    member: JSONValue,
    *,
    section: _Section,
    operation_methods: frozenset[str] = _OPERATION_METHODS,
    single_keywords: frozenset[str] = _SINGLE_SUBSCHEMAS,
    array_keywords: frozenset[str] = _SUBSCHEMA_ARRAYS,
) -> bool:
    """Return whether a keyword is understood and does not supply a private value.

    Args:
        key: Keyword outside a declaration name map.
        member: Associated value. Null carries no sample.
        section: Enclosing document or schema section.
        operation_methods: Supported operation keys. Defaults to the OpenAPI Path Item methods.
        single_keywords: Keywords holding one schema. Defaults to supported single-schema keywords.
        array_keywords: Keywords holding ordered schemas. Defaults to supported schema arrays.
    """
    # Reject unknown Path Item siblings before applying the shared privacy checks.
    if section is _Section.PATH_ITEM:
        supported_keyword = key in operation_methods or key in {"$ref", "summary", "description", "servers", "parameters"}
        if not supported_keyword:
            return False

    # Links can supply literal parameters and bodies without any sample keywords.
    if key == "links":
        return member == {}

    # External validators accept arbitrary extension and observation metadata.
    unsupported = key.casefold().startswith("x-") or _unverified_evidence(key, member)
    if unsupported:
        return False
    contains_sample = _sample_field(key) and member is not None
    if contains_sample:
        return False

    # OpenAPI 3.1 allows vocabulary extensions inside schemas. Review only known positions.
    if section is not _Section.SCHEMA:
        return True
    schema_keywords = {
        "$ref",
        "title",
        "description",
        "type",
        "format",
        "nullable",
        "deprecated",
        "readOnly",
        "writeOnly",
        "required",
        "uniqueItems",
        "properties",
    }
    return key in schema_keywords or key in single_keywords or key in array_keywords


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


def _member_section(parent: _Section, key: str, *, operation_methods: frozenset[str] = _OPERATION_METHODS) -> _Section:
    """Return the role of a checked keyword's value, defaulting to ordinary OpenAPI data.

    Args:
        parent: Section holding the keyword, never a map of declaration names.
        key: Supported document or schema keyword.
        operation_methods: Supported operation keys. Defaults to the OpenAPI Path Item methods.
    """
    # Give each map its declared value type before reading any caller-chosen name.
    if parent is _Section.DOCUMENT:
        root_sections = {"paths": _Section.PATHS, "components": _Section.COMPONENTS, "webhooks": _Section.PATH_ITEM_NAMES}
        if key in root_sections:
            return root_sections[key]
    if parent is _Section.COMPONENTS:
        component_sections = {
            "schemas": _Section.SCHEMA_NAMES,
            "responses": _Section.RESPONSE_NAMES,
            "callbacks": _Section.CALLBACK_NAMES,
            "pathItems": _Section.PATH_ITEM_NAMES,
            "requestBodies": _Section.BODY_NAMES,
            "parameters": _Section.PARAMETER_NAMES,
            "headers": _Section.HEADER_NAMES,
            "securitySchemes": _Section.SECURITY_SCHEME_NAMES,
        }
        return component_sections.get(key, _Section.OTHER)

    # OAuth flow definitions map public scope names to documentation.
    starts_flows = parent is _Section.SECURITY_SCHEME and key == "flows"
    if starts_flows:
        return _Section.FLOWS
    flow_names = {"implicit", "password", "clientCredentials", "authorizationCode"}
    named_flow = parent is _Section.FLOWS and key in flow_names
    if named_flow:
        return _Section.FLOW
    describes_scopes = parent is _Section.FLOW and key == "scopes"
    if describes_scopes:
        return _Section.SCOPE_DESCRIPTIONS

    # Inline maps have the same child definitions as their reusable counterparts.
    is_operation = parent is _Section.PATH_ITEM and key in operation_methods
    if is_operation:
        return _Section.OPERATION
    inline_parameters = parent in {_Section.PATH_ITEM, _Section.OPERATION} and key == "parameters"
    if inline_parameters:
        return _Section.PARAMETER
    if parent is _Section.OPERATION:
        if key == "requestBody":
            return _Section.BODY
        if key == "responses":
            return _Section.RESPONSES
        if key == "callbacks":
            return _Section.CALLBACK_NAMES
    # Multipart encodings describe headers for individual parts.
    media_sections = {
        (_Section.HEADER, "content"): _Section.MEDIA_NAMES,
        (_Section.PARAMETER, "content"): _Section.MEDIA_NAMES,
        (_Section.BODY, "content"): _Section.MEDIA_NAMES,
        (_Section.RESPONSE, "content"): _Section.MEDIA_NAMES,
        (_Section.MEDIA, "encoding"): _Section.ENCODING_NAMES,
    }
    media_section = media_sections.get((parent, key))
    if media_section is not None:
        return media_section
    is_header_map = parent in {_Section.RESPONSE, _Section.ENCODING} and key == "headers"
    if is_header_map:
        return _Section.HEADER_NAMES

    # Root and operation security requirements refer to named schemes.
    if key == "security":
        return _Section.SECURITY

    # Inline schemas and nested schemas use the same value restrictions.
    if key == "schema":
        return _Section.SCHEMA
    if parent is _Section.SCHEMA:
        if key == "properties":
            return _Section.SCHEMA_NAMES
        return _Section.SCHEMA
    return _Section.OTHER


def _public_archive(document: dict[str, JSONValue], public_text: frozenset[str]) -> bool:
    """Return whether a HAR has only an empty traffic list and public documentation.

    Args:
        document: Decoded HTTP archive. A missing or malformed log stays private.
        public_text: Independently vetted keys and documentation.
    """
    # Only the log can contain archive metadata. Extra top-level data is unresolved.
    supported_archive = document.keys() == {"log"} and "log" in public_text
    if not supported_archive:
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
    fields = document.items()
    public_fields = (_public_report_field(key, value, public_text) for key, value in fields)
    return all(public_fields)


def _public_report_field(key: str, value: JSONValue, public_text: frozenset[str]) -> bool:
    """Return whether a report field contains only supported public information.

    Args:
        key: Exact report member name.
        value: Documentation text or an empty list of unresolved URLs.
        public_text: Vetted field names and documentation.
    """
    if key not in public_text:
        return False
    if key == "unresolvedUrls":
        return value == []

    # Public words do not establish the meaning of arbitrary record fields.
    documentation_fields = {"summary", "description", "title", "version"}
    is_documentation = key in documentation_fields and isinstance(value, str)
    return is_documentation and value in public_text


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

    # Exchange IDs cannot be verified while populated traffic remains private.
    known_metadata = item.keys() <= supported and not item.get("exchanges", [])
    if not known_metadata:
        return False

    # A custom ID could reveal data independently of the public endpoint.
    endpoint = item["endpoint"]
    if endpoint not in public_text:
        return False
    expected_id = Service.create(item["protocol"], endpoint).id
    if item["id"] != expected_id:
        return False

    # Raw services omit status. Any unresolved issue keeps a normalized service private.
    resolved = item.get("status", "ready") == "ready" and not item.get("issues", [])
    operation_names = item.get("operationNames", [])
    public_names = (name in public_text for name in operation_names)
    return resolved and all(public_names)


def _public_source(source: SourceManifestJSON, public_text: frozenset[str]) -> bool:
    """Return whether a contributing manifest has public source details.

    Args:
        source: Validated timestamp, source digest and tool identity.
        public_text: Independently trusted digests and tool names and versions.
    """
    if source.keys() != {"createdAt", "sha256", "producer"}:
        return False
    known_source = _bounded_timestamp(source["createdAt"]) and source["sha256"] in public_text
    return known_source and _public_producer(source["producer"], public_text)


def _public_normalization(normalization: NormalizationJSON | None, public_text: frozenset[str]) -> bool:
    """Return whether normalization left only public notes and no unresolved files.

    Args:
        normalization: Optional generation metadata. A missing record passes this check.
        public_text: Independently vetted notes. An empty note list needs no terms.
    """
    if normalization is None:
        return True
    if normalization.keys() != {"policyVersion", "unassignedArtifacts", "notes"}:
        return False
    all_assigned = not normalization["unassignedArtifacts"]
    notes = normalization["notes"]
    public_notes = (note in public_text for note in notes)
    return all_assigned and all(public_notes)
