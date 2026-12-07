"""Merge validated producer records, resolving each schema choice explicitly."""

from collections.abc import Collection, Hashable, Iterable
from dataclasses import replace
from datetime import datetime, timezone
from typing import TypeVar

from ..browser import BrowserError
from .model import MAX_BUNDLE_BYTES, digest, encoded
from .records import DEFAULT_PRODUCER, Artifact, Confidence, Manifest, Producer, Service, SourceBundle
from .wire_format import ManifestJSON

MAX_MERGE_BUNDLES = 20
Item = TypeVar("Item", bound=Hashable)


def unique(values: Iterable[Item]) -> tuple[Item, ...]:
    """Return one copy of each item in first-seen order.

    Args:
        values: Hashable items, such as document IDs or immutable source records.
    """
    return tuple(dict.fromkeys(values))


def merge_artifact(prior: Artifact, incoming: Artifact) -> Artifact:
    """Return the first document with URLs, source IDs and tools from both copies.

    Keep the first document's source category.

    Args:
        prior: First document seen for this ID.
        incoming: Later document with the same ID.

    Raises:
        BrowserError: The two documents have different kinds or content.
    """
    if (prior.kind, prior.content) != (incoming.kind, incoming.content):
        raise BrowserError("Conflicting artifact IDs across producers.")
    previous_source = prior.provenance
    incoming_source = incoming.provenance
    return replace(
        prior,
        provenance=replace(
            previous_source,
            locations=unique(previous_source.locations + incoming_source.locations),
            derived_from=unique(previous_source.derived_from + incoming_source.derived_from),
            producers=unique(previous_source.producers + incoming_source.producers),
        ),
    )


def schema_document(target: Service, artifacts: dict[str, Artifact]) -> Artifact | None:
    """Return the document named by the service schema reference.

    Args:
        target: Service whose schema reference is being resolved.
        artifacts: Stored documents keyed by ID.

    Returns:
        The referenced schema document, or None if the service declares no schema.

    Raises:
        BrowserError: The service names a document missing from the index.
    """
    if target.schema_artifact is None:
        return None
    try:
        return artifacts[target.schema_artifact]
    except KeyError:
        raise BrowserError("A service references a missing artifact.") from None


def select_schema(
    prior: Service,
    incoming: Service,
    artifacts: dict[str, Artifact],
) -> Service:
    """Return the service record that supplies the schema for the merge.

    Prefer a service that names a schema, then prefer non-inferred confidence
    over inferred confidence. Keep the first service when neither names a
    schema or both schemas have the same hash and the same inference status.

    Args:
        prior: Existing service record whose schema may be selected.
        incoming: Later record of the same service whose schema may be selected.
        artifacts: Stored documents keyed by the schema reference IDs.

    Raises:
        BrowserError: The available schemas conflict and neither is preferred.
    """
    existing = schema_document(prior, artifacts)
    candidate = schema_document(incoming, artifacts)
    if existing is None:
        return incoming if candidate is not None else prior
    if candidate is None:
        return prior
    if prior.confidence is Confidence.INFERRED and incoming.confidence is not Confidence.INFERRED:
        return incoming
    if existing.sha256 == candidate.sha256:
        return prior
    if prior.confidence is not Confidence.INFERRED and incoming.confidence is Confidence.INFERRED:
        return prior
    raise BrowserError("Conflicting schemas for one service; select or rename the producer's service.")


def merge_service(prior: Service, incoming: Service, artifacts: dict[str, Artifact]) -> Service:
    """Return the service with the selected schema and combined operation references.

    Args:
        prior: First service record seen for this ID.
        incoming: Later record with the same service ID.
        artifacts: Stored documents keyed by ID for schema selection.

    Raises:
        BrowserError: The ID refers to different APIs or the schemas conflict.
    """
    if (prior.protocol, prior.endpoint) != (incoming.protocol, incoming.endpoint):
        raise BrowserError("Conflicting service IDs across producers.")
    selected = select_schema(prior, incoming, artifacts)
    return replace(
        prior,
        schema_artifact=selected.schema_artifact,
        confidence=selected.confidence,
        operation_artifacts=unique(prior.operation_artifacts + incoming.operation_artifacts),
    )


def merge_manifests(manifests: tuple[Manifest, ...]) -> Manifest:
    """Combine one to 20 manifests with at most 64 MiB of canonical input JSON.

    Args:
        manifests: Validated manifest records in merge order. Input order
            resolves ties between matching schema records.

    Returns:
        The single input record unchanged, or a new discovery manifest with
        combined documents and services. A new manifest records the merge tool
        as its producer and keeps each source's digest, producer and creation time.

    Raises:
        BrowserError: Inputs are invalid, exceed a limit or contain a conflict.
    """
    if type(manifests) is not tuple or any(type(item) is not Manifest for item in manifests):
        raise BrowserError("Merge requires validated Manifest records.")
    _validate_merge_budget(manifests)
    manifest_sizes_bytes = (len(encoded(item.to_dict()).encode()) for item in manifests)
    _validate_merge_budget(manifests, combined_input_bytes=sum(manifest_sizes_bytes))
    if len(manifests) == 1:
        return manifests[0]

    artifacts: dict[str, Artifact] = {}
    services: dict[str, Service] = {}
    sources: tuple[SourceBundle, ...] = ()
    for manifest in manifests:
        parent = SourceBundle(digest(manifest.to_dict()), manifest.producer, manifest.created_at)
        sources = unique(sources + (manifest.source_bundles or ()) + (parent,))
        for item in manifest.artifacts:
            prior = artifacts.get(item.id)
            artifacts[item.id] = merge_artifact(prior, item) if prior is not None else item
        for target in manifest.services:
            incoming = target.without_normalization()
            prior = services.get(incoming.id)
            services[incoming.id] = merge_service(prior, incoming, artifacts) if prior is not None else incoming
    source_times_utc = (datetime.fromisoformat(item.created_at.upper()).astimezone(timezone.utc) for item in manifests)
    latest = max(source_times_utc).isoformat()
    return Manifest.create(
        tuple(artifacts.values()),
        tuple(services.values()),
        _merge_producer(),
        created_at=latest,
        source_bundles=sources,
    )


def merge_bundles(bundles: Collection[object]) -> ManifestJSON:
    """Validate and merge version 1 discovery manifests supplied as JSON dictionaries.

    Args:
        bundles: Sized collection of decoded JSON values to validate as version 1 manifest dictionaries.
            The collection's iteration order is the merge order.

    Returns:
        A version 1 manifest dictionary with "format": "website-client-discovery" and "version": 1.
        A single input keeps its stage, field values and optional keys. With
        multiple inputs, "stage" is "discovery", "producer" contains the merge
        tool's "name" and "version" strings, and "createdAt" is the latest
        input timestamp string in UTC. "artifacts" and "services" are the merged
        lists of document and service dictionaries.

        For multiple inputs, "sourceBundles" is a list of dictionaries. Each
        has a "sha256" string for the source manifest's canonical JSON digest,
        a "producer" dictionary with "name" and "version" strings, and a
        "createdAt" timestamp string. For each input in merge order, the merge
        visits its recorded sources, then the input itself. Each distinct
        entry keeps its first position. A multi-input result omits "normalization".
        A single input may include "normalization", a dictionary with integer
        "policyVersion", an "unassignedArtifacts" list of document IDs, and a
        "notes" list of strings.

    Raises:
        BrowserError: An input is invalid, the shared merge limits are exceeded,
            or source records conflict.
    """
    _validate_merge_budget(bundles)
    manifests = tuple(Manifest.from_dict(value) for value in bundles)
    return merge_manifests(manifests).to_dict()


def _validate_merge_budget(
    bundles: Collection[object],
    *,
    combined_input_bytes: int = 0,
    max_bundle_count: int = MAX_MERGE_BUNDLES,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
) -> None:
    """Reject empty merges and keep input count and size within their limits.

    Args:
        bundles: Input manifests. Only their count is inspected.
        combined_input_bytes: Total UTF-8 bytes of the canonical input JSON.
            Omit to check the count before encoding the input.
        max_bundle_count: Maximum number of input manifests.
        max_bundle_bytes: Maximum combined bytes in canonical input JSON.

    Raises:
        BrowserError: No manifests were supplied or a merge limit was exceeded.
    """
    if not bundles or len(bundles) > max_bundle_count or combined_input_bytes > max_bundle_bytes:
        max_bundle_mebibytes = max_bundle_bytes // (1024 * 1024)
        raise BrowserError(f"Merge at most {max_bundle_count} bundles totaling at most {max_bundle_mebibytes} MiB.")


def _merge_producer(*, version: str = DEFAULT_PRODUCER.version) -> Producer:
    """Return the merge tool's producer record.

    Args:
        version: Installed generator version recorded for the merge tool.
    """
    return Producer("website-client-merge", version)
