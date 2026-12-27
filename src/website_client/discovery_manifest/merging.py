"""Merge validated producer records, resolving each schema choice explicitly."""

from collections.abc import Collection, Hashable, Iterable
from dataclasses import replace
from datetime import datetime, timezone
from itertools import chain
from typing import TypeVar

from ..browser import BrowserError
from .disputed_required_fields import disputed_fields
from .model import MAX_MANIFEST_BYTES, digest, encoded
from .records import DEFAULT_PRODUCER, Artifact, Confidence, Exchange, Manifest, Producer, Service, SourceManifest

MAX_MERGE_MANIFESTS = 20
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
    # Add field details only after confidence has failed to select a winner.
    disputed_names = disputed_fields(existing, candidate)
    if disputed_names:
        field_list = ", ".join(disputed_names)
        raise BrowserError(f"Conflicting schemas for one service. Disputed required fields: {field_list}")
    raise BrowserError("Conflicting schemas for one service; select or rename the producer's service.")


def merge_service(prior: Service, incoming: Service, artifacts: dict[str, Artifact]) -> Service:
    """Return the service with the selected schema, combined operations and all HAR sources per exchange.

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
    exchanges = _merge_exchanges(prior, incoming)
    operations = unique(prior.operation_artifacts + incoming.operation_artifacts)
    return replace(
        prior,
        schema_artifact=selected.schema_artifact,
        confidence=selected.confidence,
        exchanges=exchanges,
        operation_artifacts=operations,
    )


def _merge_exchanges(prior: Service, incoming: Service) -> tuple[Exchange, ...] | None:
    """Return sorted exchange IDs with all HAR references, or None for two legacy services.

    Args:
        prior: Existing observations for the service.
        incoming: Observations from the next producer.
    """
    # Missing inventories cannot establish a zero count.
    both_unknown = prior.exchanges is None and incoming.exchanges is None
    if both_unknown:
        return None
    # One exchange can occur in multiple reordered copies.
    previous = prior.exchanges or ()
    additional = incoming.exchanges or ()
    observations = chain(previous, additional)
    sources_by_exchange: dict[str, set[str]] = {}
    for exchange in observations:
        source_ids = sources_by_exchange.setdefault(exchange.id, set())
        source_ids.update(exchange.source_artifacts)

    # Sort both levels so input order cannot change the saved inventory.
    ordered_ids = sorted(sources_by_exchange)
    merged = (_exchange_with_sources(exchange_id, sources_by_exchange[exchange_id]) for exchange_id in ordered_ids)
    return tuple(merged)


def _exchange_with_sources(exchange_id: str, sources: set[str]) -> Exchange:
    """Return a single observation with deterministic source order.

    Args:
        exchange_id: Stable ID shared by all copies of the exchange.
        sources: Distinct HAR IDs that contain this observation.
    """
    ordered_sources = sorted(sources)
    return Exchange(exchange_id, tuple(ordered_sources))


def merge_manifests(manifests: tuple[Manifest, ...]) -> Manifest:
    """Combine one to 20 manifests with at most 64 MiB of canonical input JSON.

    Args:
        manifests: Validated manifest records in merge order. Input order
            resolves ties between matching schema records.

    Returns:
        The single input record unchanged, or a new discovery manifest with
        combined documents and services. A new manifest records the merge tool
        as its producer and uses the latest creation time in UTC. Its source records include the inputs' digests, producers and creation times.
        Existing source records and each input's own source record are deduplicated in first-seen order. Use Manifest.to_dict() for version 1 JSON.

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
    sources: tuple[SourceManifest, ...] = ()
    for manifest in manifests:
        parent = SourceManifest(digest(manifest.to_dict()), manifest.producer, manifest.created_at)
        sources = unique(sources + (manifest.source_manifests or ()) + (parent,))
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
        source_manifests=sources,
    )


def _validate_merge_budget(
    manifests: Collection[object],
    *,
    combined_input_bytes: int = 0,
    max_manifest_count: int = MAX_MERGE_MANIFESTS,
    max_manifest_bytes: int = MAX_MANIFEST_BYTES,
) -> None:
    """Reject empty merges and keep input count and size within their limits.

    Args:
        manifests: Input manifests. Only their count is inspected.
        combined_input_bytes: Total UTF-8 bytes of the canonical input JSON.
            Omit to check the count before encoding the input.
        max_manifest_count: Maximum number of input manifests.
        max_manifest_bytes: Maximum combined bytes in canonical input JSON.

    Raises:
        BrowserError: No manifests were supplied or a merge limit was exceeded.
    """
    if not manifests or len(manifests) > max_manifest_count or combined_input_bytes > max_manifest_bytes:
        max_manifest_mebibytes = max_manifest_bytes // (1024 * 1024)
        raise BrowserError(f"Merge at most {max_manifest_count} manifests totaling at most {max_manifest_mebibytes} MiB.")


def _merge_producer(*, version: str = DEFAULT_PRODUCER.version) -> Producer:
    """Return the merge tool's producer record.

    Args:
        version: Installed generator version recorded for the merge tool.
    """
    return Producer("website-client-merge", version)
