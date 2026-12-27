"""Immutable domain records; version 1 JSON is validated at both boundaries."""

from collections.abc import Mapping
from dataclasses import MISSING, dataclass, field, fields, replace
from datetime import datetime, timezone
from enum import StrEnum
from functools import cache
from types import UnionType
from typing import Any, ClassVar, Generic, Self, TypeVar, cast, get_args, get_origin, get_type_hints

from ..browser import BrowserError
from .validation import validate_manifest_json, validate_record
from .wire_format import (
    FORMAT,
    MAX_ARTIFACT_BYTES,
    PRODUCER,
    VERSION,
    ArtifactJSON,
    ExchangeJSON,
    ManifestJSON,
    NormalizationJSON,
    ProducerJSON,
    ProvenanceJSON,
    ServiceJSON,
    SourceManifestJSON,
    endpoint_url,
    sha256,
)

SERVICE_ID_HEX_CHARACTERS = 16
EnumValue = TypeVar("EnumValue", bound=StrEnum)
SerializedRecord = TypeVar("SerializedRecord", bound=Mapping[str, object], covariant=True)


class Protocol(StrEnum):
    OPENAPI = "openapi"
    GRAPHQL = "graphql"


class Kind(StrEnum):
    REPORT = "report"
    HAR = "har"
    OPENAPI = "openapi"
    GRAPHQL_SCHEMA = "graphql-schema"
    GRAPHQL_OPERATIONS = "graphql-operations"


class Source(StrEnum):
    CAPTURED = "captured"
    DOWNLOADED = "downloaded"
    INFERRED = "inferred"
    FRONTEND = "frontend"
    EXTERNAL = "external"
    NORMALIZED = "normalized"
    REPORT = "report"


class Confidence(StrEnum):
    PUBLISHED = "published"
    INFERRED = "inferred"
    EXTERNAL = "external"
    OBSERVED = "observed"
    DECLARED = "declared"


class Status(StrEnum):
    READY = "ready"
    REVIEW_REQUIRED = "review_required"
    BLOCKED = "blocked"


class Stage(StrEnum):
    DISCOVERY = "discovery"
    NORMALIZED = "normalized"


def json_field(name: str, *, default: object = MISSING, omit_none: bool = False) -> Any:
    """Declare a dataclass field with its public JSON key.

    Args:
        name: Key to use when reading or writing the field as JSON.
        default: Value for an omitted field. The dataclass sentinel means the
            constructor requires a value.
        omit_none: Skip writing this key if its value is None.

    Returns:
        A dataclass field declaration. The declared value type comes from the
        class annotation that the caller writes beside this declaration.
    """
    return field(default=default, metadata={"json": name, "omit_none": omit_none})


@cache
def record_types(cls: type["Record[Mapping[str, object]]"]) -> Mapping[str, object]:
    """Look up the Python annotations used to check fields on a record class.

    Args:
        cls: Dataclass that declares the record's types.

    Returns:
        A cached dictionary whose keys are Python attribute names and whose
        values are resolved annotations, including ClassVar annotations.
        Treat the returned dictionary as read-only.
    """
    return get_type_hints(cls)


def matches(value: object, expected: object) -> bool:
    """Require exact runtime types, recursively checking immutable tuples and optional fields.

    Args:
        value: Value passed to the record constructor.
        expected: Resolved runtime annotation from the record declaration.
    """
    if get_origin(expected) is UnionType:
        return any(matches(value, option) for option in get_args(expected))
    if get_origin(expected) is tuple:
        return type(value) is tuple and all(matches(item, get_args(expected)[0]) for item in value)
    return type(value) is expected


def encode(value: object) -> object:
    """Convert a record value to an equivalent JSON-compatible value.

    Args:
        value: Scalar, nested record, enum or tuple already held by the record.

    Returns:
        Scalars pass through. Records become dictionaries, enums become their
        string values and tuples become lists.
    """
    if isinstance(value, Record):
        return value.to_dict()
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, tuple):
        return [encode(item) for item in value]
    return value


def decode(value: Any, expected: object) -> object:
    """Rebuild a record field from JSON that already passed schema validation.

    Args:
        value: Decoded JSON value from one validated field.
        expected: The record field's resolved Python annotation.

    Returns:
        A tuple for a JSON array annotated as a tuple, a Record instance for a
        record field, or a StrEnum member for a string enum field. Scalars pass
        through, including None for an optional field with a JSON null.
    """
    if get_origin(expected) is UnionType:
        if value is None and type(None) in get_args(expected):
            return None
        expected = next(option for option in get_args(expected) if option is not type(None))
    if get_origin(expected) is tuple:
        return tuple(decode(item, get_args(expected)[0]) for item in value)
    if isinstance(expected, type) and issubclass(expected, Record):
        return expected.from_dict(value)
    if isinstance(expected, type) and issubclass(expected, StrEnum):
        return expected(value)
    return value


class Record(Generic[SerializedRecord]):
    """Read and write dataclass fields according to their names and JSON metadata."""

    __slots__ = ()
    SCHEMA: ClassVar[str]

    def __post_init__(self) -> None:
        """Enforce exact annotated types and validate the serialized record against its schema."""
        for member in fields(self):
            if not matches(getattr(self, member.name), record_types(type(self))[member.name]):
                raise BrowserError(f"Invalid {type(self).__name__}.{member.name} type.")
        self.validate_json(self.to_dict())

    @classmethod
    def validate_json(cls, value: object) -> None:
        """Validate against the complete manifest schema or this record's part of it.

        Args:
            value: Decoded JSON data for the record.

        Raises:
            BrowserError: The data fails the applicable schema or checks.
        """
        if cls.SCHEMA == "":
            validate_manifest_json(value)
        else:
            validate_record(cls.SCHEMA, value)

    @classmethod
    def from_dict(cls, value: object) -> Self:
        """Validate decoded JSON and construct a record with typed field values.

        Args:
            value: Decoded JSON object for this record type. For example, a
                Producer takes a dictionary with "name" and "version" strings.

        Returns:
            An instance of the requested record type. Nested objects become
            records and arrays become tuples where the field annotations require them.

        Raises:
            BrowserError: The input or a decoded field fails validation.
        """
        cls.validate_json(value)
        document = cast(Mapping[str, object], value)
        values = {}
        for member in fields(cls):
            name = member.metadata.get("json", member.name)
            if name in document:
                values[member.name] = decode(document[name], record_types(cls)[member.name])
        return cls(**values)

    def to_dict(self) -> SerializedRecord:
        """Serialize this record as a new dictionary keyed by its JSON field names.

        Returns:
            Each key is the declared JSON name, such as "createdAt" for a
            Manifest's created_at field. Keys without a custom JSON name use
            the Python field name. Values are scalars, nested dictionaries
            for records, strings for string enums, and lists for tuples.
            A None value stays in the dictionary and encodes as JSON null.
            A field marked omit_none has no key when its value is None.
            For example, a Service includes "schemaArtifact": None when no
            schema is assigned and omits "status" until a readiness status is assigned.
        """
        result: dict[str, object] = {}
        for member in fields(self):
            value = getattr(self, member.name)
            if value is None and member.metadata.get("omit_none"):
                continue
            result[member.metadata.get("json", member.name)] = encode(value)
        return cast(SerializedRecord, result)


@dataclass(frozen=True, slots=True)
class Producer(Record[ProducerJSON]):
    SCHEMA = "#/$defs/producer"
    name: str
    version: str


DEFAULT_PRODUCER = Producer(**PRODUCER)


@dataclass(frozen=True, slots=True)
class Provenance(Record[ProvenanceJSON]):
    SCHEMA = "#/$defs/artifact/properties/provenance"
    source: Source
    locations: tuple[str, ...]
    derived_from: tuple[str, ...] = json_field("derivedFrom")
    producers: tuple[Producer, ...]


@dataclass(frozen=True, slots=True)
class Artifact(Record[ArtifactJSON]):
    SCHEMA = "#/$defs/artifact"
    _MAX_CONTENT_BYTES: ClassVar[int] = MAX_ARTIFACT_BYTES
    id: str
    name: str
    kind: Kind
    content: str
    sha256: str
    provenance: Provenance

    @classmethod
    def create(
        cls,
        name: str,
        kind: Kind | str,
        content: str,
        source: Source | str,
        *,
        locations: tuple[str, ...] = (),
        derived_from: tuple[str, ...] = (),
        producer: Producer | None = None,
    ) -> Self:
        """Build a stored document with content hashes and sorted source references.

        Args:
            name: Filename to use for the stored document.
            kind: Document category as a Kind member or string such as "openapi".
            content: Exact text of the document.
            source: How the document was obtained, as a Source member or string such as "external".
            locations: URLs associated with the document.
            derived_from: IDs of other manifest documents that supplied its contents.
            producer: Tool that supplied the document. Omit to record the generator.

        Returns:
            An immutable document record. Its ID derives from the kind, filename and text. Its SHA-256 hash covers the exact UTF-8 text.
            Provenance contains the source category, the producer and sorted, deduplicated source URLs and document IDs.

        Raises:
            BrowserError: A document field or its source details fail validation.
        """
        document_kind = _record_enum(kind, Kind)
        if type(name) is not str or type(content) is not str:
            raise BrowserError("Artifact name and content must be strings.")
        document_source = _record_enum(source, Source)
        provenance = Provenance(
            document_source,
            locations,
            derived_from,
            (_producer_or_default(producer),),
        )
        provenance = replace(
            provenance,
            locations=tuple(sorted(set(provenance.locations))),
            derived_from=tuple(sorted(set(provenance.derived_from))),
        )
        return cls(
            "artifact-" + sha256(document_kind.value + "\0" + name + "\0" + content),
            name,
            document_kind,
            content,
            sha256(content),
            provenance,
        )

    def __post_init__(self) -> None:
        """Validate record structure, UTF-8 content size and the recorded content digest."""
        Record.__post_init__(self)
        if len(self.content.encode("utf-8")) > self._MAX_CONTENT_BYTES:
            raise BrowserError("Artifact exceeds the 32 MiB limit.")
        if sha256(self.content) != self.sha256:
            raise BrowserError("Artifact hash mismatch; no generation was performed.")


@dataclass(frozen=True, slots=True)
class Exchange(Record[ExchangeJSON]):
    """One observed request and response with the IDs of all HAR files that contain it."""

    SCHEMA = "#/$defs/exchange"
    id: str
    source_artifacts: tuple[str, ...] = json_field("sourceArtifacts")


@dataclass(frozen=True, slots=True)
class Service(Record[ServiceJSON]):
    SCHEMA = "#/$defs/service"
    _ID_HEX_CHARACTERS: ClassVar[int] = SERVICE_ID_HEX_CHARACTERS
    id: str
    protocol: Protocol
    endpoint: str
    schema_artifact: str | None = json_field("schemaArtifact")
    operation_artifacts: tuple[str, ...] = json_field("operationArtifacts")
    confidence: Confidence
    status: Status | None = json_field("status", default=None, omit_none=True)
    issues: tuple[str, ...] | None = json_field("issues", default=None, omit_none=True)
    operation_names: tuple[str, ...] | None = json_field("operationNames", default=None, omit_none=True)
    source_schema_artifact: str | None = json_field("sourceSchemaArtifact", default=None, omit_none=True)
    compiled_operations_artifact: str | None = json_field("compiledOperationsArtifact", default=None, omit_none=True)
    exchanges: tuple[Exchange, ...] | None = json_field("exchanges", default=None, omit_none=True)

    @property
    def observation_count(self) -> int | None:
        """Return the number of distinct exchanges, or None if the manifest omitted the list."""
        # Missing evidence cannot establish a zero count.
        if self.exchanges is None:
            return None
        return len(self.exchanges)

    @classmethod
    def create(
        cls,
        protocol: Protocol | str,
        endpoint: str,
        schema: str | None = None,
        operations: tuple[str, ...] = (),
        confidence: Confidence | str = Confidence.EXTERNAL,
        identifier: str | None = None,
    ) -> Self:
        """Build a canonical service record with operation references in first-seen order.

        Args:
            protocol: API protocol as a Protocol member or string such as "graphql".
            endpoint: HTTPS API address to canonicalize.
            schema: ID of the schema document, if available.
            operations: IDs of operation documents assigned to this endpoint.
            confidence: How the API definition was obtained, as a Confidence member or string such as "external".
            identifier: Explicit service ID. Omit to derive one from the endpoint and protocol.

        Returns:
            An immutable Service with a canonical HTTPS endpoint, an optional schema ID, and unique operation IDs in first-seen order.
            The operation tuple is empty if no operations were supplied. Normalization fields are unset.

        Raises:
            BrowserError: An input fails service validation.
        """
        service_protocol = _record_enum(protocol, Protocol)
        evidence_confidence = _record_enum(confidence, Confidence)
        endpoint = endpoint_url(endpoint)
        if identifier is None:
            service_hash = sha256(service_protocol.value + "\0" + endpoint)
            identifier = "service-" + service_hash[: cls._ID_HEX_CHARACTERS]
        target = cls(
            identifier,
            service_protocol,
            endpoint,
            schema,
            operations,
            evidence_confidence,
        )
        return replace(target, operation_artifacts=tuple(dict.fromkeys(operations)))

    def without_normalization(self) -> Self:
        """Restore the source schema reference and clear derived normalization results."""
        return replace(
            self,
            schema_artifact=self.source_schema_artifact or self.schema_artifact,
            source_schema_artifact=None,
            compiled_operations_artifact=None,
            status=None,
            issues=None,
            operation_names=None,
        )

    def __post_init__(self) -> None:
        """Reject duplicate exchange IDs or an endpoint outside the canonical HTTPS format."""
        # Validate the record types before inspecting individual exchange IDs.
        Record.__post_init__(self)
        exchanges = self.exchanges or ()
        distinct_ids = {exchange.id for exchange in exchanges}
        has_duplicate_ids = len(distinct_ids) != len(exchanges)
        if has_duplicate_ids:
            raise BrowserError("Duplicate exchange ID within a service.")

        # Merges rely on the endpoint already having its canonical spelling.
        canonical_endpoint = endpoint_url(self.endpoint)
        if canonical_endpoint != self.endpoint:
            raise BrowserError("Service endpoint must be canonical HTTPS.")


@dataclass(frozen=True, slots=True)
class SourceManifest(Record[SourceManifestJSON]):
    SCHEMA = "#/properties/sourceBundles/items"
    sha256: str
    producer: Producer
    created_at: str = json_field("createdAt")


@dataclass(frozen=True, slots=True)
class Normalization(Record[NormalizationJSON]):
    SCHEMA = "#/properties/normalization"
    policy_version: int = json_field("policyVersion")
    unassigned_artifacts: tuple[str, ...] = json_field("unassignedArtifacts")
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Manifest(Record[ManifestJSON]):
    SCHEMA = ""
    _FORMAT_NAME: ClassVar[str] = FORMAT
    _FORMAT_VERSION: ClassVar[int] = VERSION
    format: str
    version: int
    stage: Stage
    producer: Producer
    created_at: str = json_field("createdAt")
    artifacts: tuple[Artifact, ...]
    services: tuple[Service, ...]
    source_manifests: tuple[SourceManifest, ...] | None = json_field("sourceBundles", default=None, omit_none=True)
    normalization: Normalization | None = json_field("normalization", default=None, omit_none=True)

    @classmethod
    def create(
        cls,
        artifacts: tuple[Artifact, ...] = (),
        services: tuple[Service, ...] = (),
        producer: Producer | None = None,
        *,
        created_at: str | None = None,
        source_manifests: tuple[SourceManifest, ...] | None = None,
    ) -> Self:
        """Build a discovery-stage manifest with the current format name and version.

        Args:
            artifacts: Stored documents and their source details.
            services: API endpoints and the document IDs assigned to them.
            producer: Tool that supplied the manifest. Omit to record the generator.
            created_at: Creation time with timezone. Omit to use the current UTC time.
            source_manifests: Source manifest digests, tools and creation times.
                Omit when there are no input manifests to reference.

        Returns:
            A validated discovery record with the supplied documents and service
            references. Call to_dict() for its version 1 dictionary, including any
            supplied source manifests.
        """
        return cls(
            cls._FORMAT_NAME,
            cls._FORMAT_VERSION,
            Stage.DISCOVERY,
            _producer_or_default(producer),
            created_at if created_at is not None else datetime.now(timezone.utc).isoformat(),
            artifacts,
            services,
            source_manifests=source_manifests,
        )


def _producer_or_default(producer: Producer | None, *, default_producer: Producer = DEFAULT_PRODUCER) -> Producer:
    """Return the supplied producer, or the generator's producer record for None.

    Args:
        producer: Tool record supplied by the caller, if known.
        default_producer: Generator tool record used when producer is None.
    """
    return producer if producer is not None else default_producer


def _record_enum(value: str, enum_type: type[EnumValue]) -> EnumValue:
    """Resolve a string field value to a member of the enum declared for that field.

    Args:
        value: Exact string or a member of enum_type.
        enum_type: Enum that defines the allowed values for this field.

    Returns:
        The enum member with the supplied value.

    Raises:
        BrowserError: The value does not belong to the requested enum.
    """
    if type(value) not in (str, enum_type):
        raise BrowserError(f"Expected a {enum_type.__name__} member or its string value.")
    try:
        return enum_type(value)
    except ValueError:
        raise BrowserError(f"Unknown {enum_type.__name__} value.") from None
