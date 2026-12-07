"""Validate records, merge evidence and determine which services can generate a client."""

import copy
import json

import pytest

from tests.support.api_bundles import FIXTURES, graphql_bundle, openapi_bundle
from website_client.browser import BrowserError
from website_client.discovery_manifest import digest, encoded, merge_manifests, read_bundle, validate_bundle, write_bundle
from website_client.discovery_manifest.records import Artifact, Manifest, Protocol, Service, Status
from website_client.normalization import choose_service, normalize_bundle, normalize_manifest, select_service


def test_endpoint_identity_normalizes_default_port_and_hostname() -> None:
    """Equivalent hostnames and default ports produce the same canonical service."""
    first = Service.create("graphql", "https://EXAMPLE.test:443/graphql")
    second = Service.create("graphql", "https://example.test/graphql")

    assert first == second
    assert Service.create("openapi", "https://example.test").endpoint.endswith("/")


def test_provenance_cycles_are_rejected():
    """Mutually derived artifacts make bundle validation reject the cycle."""
    value = graphql_bundle()
    first, second = value["artifacts"]
    first["provenance"]["derivedFrom"] = [second["id"]]
    second["provenance"]["derivedFrom"] = [first["id"]]

    with pytest.raises(BrowserError, match="cycle"):
        validate_bundle(value)


def test_manifest_rejects_malformed_source_timestamp() -> None:
    """Decoded manifests with malformed creation timestamps fail validation before use."""
    bundle = graphql_bundle()
    bundle["createdAt"] = "not a timestamp"

    with pytest.raises(BrowserError, match="Invalid discovery bundle"):
        Manifest.from_dict(bundle)


def test_merge_uses_timestamp_instant_instead_of_timezone_text_order() -> None:
    """Merging selects the later instant even when timezone text sorts differently."""
    first, second = graphql_bundle(), graphql_bundle()
    first["createdAt"] = "2026-11-01T01:00:00+02:00"
    second["createdAt"] = "2026-11-01T00:00:00Z"

    expected_timestamp = "2026-11-01T00:00:00+00:00"
    inputs = (Manifest.from_dict(first), Manifest.from_dict(second))

    merged = merge_manifests(inputs)
    saved = merged.to_dict()

    assert saved["createdAt"] == expected_timestamp, f"Expected the latest timestamp in UTC, got {saved['createdAt']}"


def test_producer_readiness_is_recomputed():
    """Normalization blocks an unsupported producer readiness claim and selection fails."""
    value = graphql_bundle(schema=False, operations=False)
    value["stage"] = "normalized"
    value["services"][0]["status"] = "ready"

    normalized = normalize_bundle(value)

    assert normalized["services"][0]["status"] == "blocked"

    with pytest.raises(BrowserError):
        choose_service(normalized)


@pytest.mark.parametrize("version", [True, 2, "1", 1.0])
def test_unsupported_versions_are_rejected(version):
    """Each unsupported version value fails manifest validation."""
    bundle = openapi_bundle()
    bundle["version"] = version

    with pytest.raises(BrowserError, match="version"):
        validate_bundle(bundle)


@pytest.mark.parametrize(
    "change",
    [
        "hash",
        "missing-reference",
        "duplicate-id",
        "unknown-field",
        "unsafe-name",
        "unsafe-endpoint",
    ],
)
def test_invalid_bundles_are_rejected(change):
    """Each malformed hash, reference, ID, field, name, or endpoint is rejected."""
    bundle = openapi_bundle()
    if change == "hash":
        bundle["artifacts"][0]["content"] += "changed"
    elif change == "missing-reference":
        bundle["services"][0]["schemaArtifact"] = "missing"
    elif change == "duplicate-id":
        bundle["artifacts"].append(copy.deepcopy(bundle["artifacts"][0]))
    elif change == "unknown-field":
        bundle["loadFromPath"] = "/private/file"
    elif change == "unsafe-name":
        bundle["artifacts"][0]["name"] = "../../outside"
    else:
        bundle["services"][0]["endpoint"] = "https://user:secret@example.test"
    with pytest.raises(BrowserError):
        validate_bundle(bundle)


def test_manifest_transport_is_private_self_contained_and_exclusive(tmp_path):
    """Transport writes private readable files and refuses to overwrite existing output."""
    original = graphql_bundle()
    output = tmp_path / "manifest.json"

    write_bundle(original, output)

    assert read_bundle(tmp_path) == original
    assert output.stat().st_mode & 0o777 == 0o600
    with pytest.raises(BrowserError):
        write_bundle(original, output)
    assert read_bundle(output) == original


def test_normalization_is_idempotent_and_preserves_source_artifacts():
    """Repeated normalization preserves source evidence and reports ready operations."""
    source = graphql_bundle()

    first = normalize_bundle(source)

    assert encoded(first) == encoded(normalize_bundle(first))
    assert source["stage"] == "discovery"
    assert first["services"][0]["status"] == "ready"
    assert first["services"][0]["operationNames"] == ["CreateItem", "GetItem"]
    source_artifacts = {item["id"]: item for item in source["artifacts"]}
    normalized_artifacts = {item["id"]: item for item in first["artifacts"]}
    for artifact_id, expected_artifact in source_artifacts.items():
        actual_artifact = normalized_artifacts[artifact_id]
        assert actual_artifact == expected_artifact


def test_external_schema_producer_completes_a_capture() -> None:
    """An independent schema completes captured operations while retaining both sources."""
    walk = graphql_bundle(schema=False)
    upstream = graphql_bundle(operations=False)
    upstream["producer"] = {"name": "independent-schema-registry", "version": "2026-11"}

    expected_source_hashes = {digest(walk), digest(upstream)}
    inputs = (Manifest.from_dict(walk), Manifest.from_dict(upstream))

    normalized = normalize_manifest(merge_manifests(inputs))

    selected = normalized.services[0]
    actual_source_hashes = {item.sha256 for item in normalized.source_bundles or ()}
    assert selected.status is Status.READY, f"Expected a ready service, got {selected.status}"
    assert actual_source_hashes >= expected_source_hashes, f"Missing source digests: {expected_source_hashes - actual_source_hashes}"
    assert len(selected.operation_artifacts) == 1, "The merged service must retain its one captured operation document"


@pytest.mark.parametrize("reverse", [False, True])
def test_merge_published_schema_replaces_previously_normalized_inference(reverse: bool) -> None:
    """Published schemas replace normalized inference regardless of merge order.

    Args:
        reverse: Merge the published source first when true.
    """
    inferred = normalize_manifest(Manifest.from_dict(openapi_bundle(inferred=True)))
    published = Manifest.from_dict(openapi_bundle())
    inputs = (published, inferred) if reverse else (inferred, published)
    expected_schema_id = published.artifacts[0].id

    normalized = normalize_manifest(merge_manifests(inputs))

    target = normalized.services[0]
    assert target.status is Status.READY, f"Expected a ready service, got {target.status}"
    assert target.source_schema_artifact == expected_schema_id, "Normalization must retain the published schema as the source"

    definitions = {item.id: item for item in normalized.artifacts}
    selected_definition = definitions.get(target.schema_artifact) if target.schema_artifact is not None else None
    assert selected_definition is not None, "The ready service must reference an existing schema document"
    spec = json.loads(selected_definition.content)
    assert not spec.get("x-discovery-inferred"), "The selected schema must be the published definition"


def test_merge_accepts_rfc3339_lowercase_timestamp() -> None:
    """Lowercase RFC3339 timestamps merge into a canonical UTC timestamp."""
    first, second = graphql_bundle(), graphql_bundle()
    first["createdAt"] = "2026-10-31T00:00:00Z"
    second["createdAt"] = "2026-11-01t00:00:00z"

    expected_timestamp = "2026-11-01T00:00:00+00:00"
    inputs = (Manifest.from_dict(first), Manifest.from_dict(second))

    merged = merge_manifests(inputs)
    saved = merged.to_dict()

    assert saved["createdAt"] == expected_timestamp, f"Expected the latest timestamp in UTC, got {saved['createdAt']}"


def test_conflicting_inferred_schemas_do_not_depend_on_input_order() -> None:
    """Different inferred schemas are rejected in either merge order."""
    first, second = openapi_bundle(inferred=True), openapi_bundle(inferred=True)
    spec = json.loads(second["artifacts"][0]["content"])
    spec["info"]["title"] = "A different sample"
    replacement = Artifact.create("other.json", "openapi", encoded(spec), "inferred")
    second["artifacts"] = [replacement.to_dict()]
    second["services"][0]["schemaArtifact"] = replacement.id
    first_manifest = Manifest.from_dict(first)
    second_manifest = Manifest.from_dict(second)

    for inputs in ((first_manifest, second_manifest), (second_manifest, first_manifest)):
        with pytest.raises(BrowserError, match="Conflicting schemas"):
            merge_manifests(inputs)


def test_operations_are_not_bound_by_schema_similarity():
    """A similar service without associated operations remains blocked."""
    bundle = graphql_bundle()
    other = copy.deepcopy(bundle["services"][0])
    other.update(id="other-api", endpoint="https://other.test/graphql", operationArtifacts=[])
    bundle["services"].append(other)

    normalized = normalize_bundle(bundle)

    assert normalized["services"][0]["status"] == "ready"
    assert normalized["services"][1]["status"] == "blocked"


def test_multiple_ready_services_require_selection() -> None:
    """Multiple ready services require an explicit ID before GraphQL can be selected."""
    rest = Manifest.from_dict(openapi_bundle())
    graphql = Manifest.from_dict(graphql_bundle())
    graph_service_id = graphql.services[0].id

    normalized = normalize_manifest(merge_manifests((rest, graphql)))

    with pytest.raises(BrowserError, match="--service"):
        select_service(normalized)
    selected = select_service(normalized, graph_service_id)
    assert selected.protocol is Protocol.GRAPHQL, f"Expected the selected GraphQL service, got {selected.protocol}"


def test_inferred_contract_requires_explicit_acceptance():
    """Inferred contracts require explicit acceptance before service selection succeeds."""
    normalized = normalize_bundle(openapi_bundle(inferred=True))

    assert normalized["services"][0]["status"] == "review_required"
    with pytest.raises(BrowserError):
        choose_service(normalized, normalized["services"][0]["id"])
    accepted = choose_service(normalized, allow_inferred=True)

    assert accepted["status"] == "review_required"


def test_conflicting_operations_block_one_service_without_discarding_evidence() -> None:
    """Conflicting operations block their service while preserving the conflicting artifact."""
    bundle = graphql_bundle()
    conflict = Artifact.create(
        "conflict.graphql",
        "graphql-operations",
        "query GetItem($id: ID!) { item(id: $id) { id } }",
        "frontend",
    )
    bundle["artifacts"].append(conflict.to_dict())
    bundle["services"][0]["operationArtifacts"].append(conflict.id)

    normalized = normalize_bundle(bundle)

    assert normalized["services"][0]["status"] == "blocked"
    assert "Conflicting" in normalized["services"][0]["issues"][0]
    assert any(item["id"] == conflict.id for item in normalized["artifacts"])


def test_unbound_frontend_write_can_be_explicitly_associated() -> None:
    """Explicitly associating an unassigned frontend document makes its service ready."""
    bundle = graphql_bundle(operations=False)
    document = Artifact.create(
        "declared.graphql",
        "graphql-operations",
        (FIXTURES / "operations.graphql").read_text(),
        "frontend",
    )
    bundle["artifacts"].append(document.to_dict())

    incomplete = normalize_bundle(bundle)

    assert document.id in incomplete["normalization"]["unassignedArtifacts"]

    complete = normalize_bundle(bundle, bind_operations=[bundle["services"][0]["id"] + "=declared.graphql"])

    assert complete["services"][0]["status"] == "ready"
    assert complete["artifacts"][1]["provenance"]["source"] == "frontend"


def test_form_inventory_is_retained_without_fabricating_a_callable_contract() -> None:
    """Form reports retain their content without creating a selectable service."""
    item = Artifact.create(
        "exploration.json",
        "report",
        json.dumps({"forms": [{"action": "/submit", "method": "POST"}]}),
        "report",
    )
    normalized = normalize_manifest(Manifest.create((item,)))

    assert not normalized.services, "A form inventory must not create an API service"
    assert normalized.artifacts[0].content == item.content, "Normalization must preserve the form report"
    with pytest.raises(BrowserError):
        select_service(normalized)
