"""Merge validated producer records, resolving each schema choice explicitly."""

from collections.abc import Collection, Hashable, Iterable
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, TypeVar

from ..browser import BrowserError
from .model import MAX_BUNDLE_BYTES, digest, encoded
from .records import DEFAULT_PRODUCER, Artifact, Confidence, Manifest, Producer, Service, SourceBundle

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

    Prefer a supplied schema over a missing one and a schema from another source
    over an inferred schema. Keep the first service when neither has a schema.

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


def merge_manifests(
    manifests: tuple[Manifest, ...],
    *,
    max_bundle_count: int = MAX_MERGE_BUNDLES,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
    merge_producer_version: str = DEFAULT_PRODUCER.version,
) -> Manifest:
    """Combine manifests, retaining the source digests and merged service records.

    Args:
        manifests: Validated manifests in input order.
        max_bundle_count: Maximum number of input manifests.
        max_bundle_bytes: Maximum combined bytes in the canonical input JSON.
        merge_producer_version: Version to record for the tool that merged the inputs.

    Returns:
        A new discovery manifest for multiple inputs, or the single input unchanged.

    Raises:
        BrowserError: Inputs are invalid, exceed a limit or contain a conflict.
    """
    if type(manifests) is not tuple or any(type(item) is not Manifest for item in manifests):
        raise BrowserError("Merge requires validated Manifest records.")
    if not manifests or len(manifests) > max_bundle_count:
        raise BrowserError(_merge_limit_message(max_bundle_count, max_bundle_bytes))
    manifest_sizes_bytes = (len(encoded(item.to_dict()).encode()) for item in manifests)
    if sum(manifest_sizes_bytes) > max_bundle_bytes:
        raise BrowserError(_merge_limit_message(max_bundle_count, max_bundle_bytes))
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
        Producer("website-client-merge", merge_producer_version),
        created_at=latest,
        source_bundles=sources,
    )


def _merge_limit_message(max_bundle_count: int, max_bundle_bytes: int) -> str:
    """Describe both merge limits in the validation error.

    Args:
        max_bundle_count: Maximum number of input manifests.
        max_bundle_bytes: Maximum combined bytes in canonical input JSON.
    """
    mebibytes, remainder_bytes = divmod(max_bundle_bytes, 1024 * 1024)
    byte_unit = "byte" if max_bundle_bytes == 1 else "bytes"
    size = f"{max_bundle_bytes:,} {byte_unit}" if remainder_bytes else f"{mebibytes} MiB"
    bundle_unit = "bundle" if max_bundle_count == 1 else "bundles"
    return f"Merge at most {max_bundle_count} {bundle_unit} totaling at most {size}."


def merge_bundles(
    bundles: Collection[dict[str, Any]],
    *,
    max_bundle_count: int = MAX_MERGE_BUNDLES,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
) -> dict[str, Any]:
    """Validate serialized manifests and return the combined manifest dictionary.

    Args:
        bundles: Manifests in input order, keyed by public JSON field names.
        max_bundle_count: Maximum number of input manifests.
        max_bundle_bytes: Maximum combined bytes in canonical input JSON.
    """
    if not bundles or len(bundles) > max_bundle_count:
        raise BrowserError(_merge_limit_message(max_bundle_count, max_bundle_bytes))
    manifests = tuple(Manifest.from_dict(value) for value in bundles)
    result = merge_manifests(manifests, max_bundle_count=max_bundle_count, max_bundle_bytes=max_bundle_bytes)
    return result.to_dict()
