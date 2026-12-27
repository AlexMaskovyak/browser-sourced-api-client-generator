"""Domain records reject invalid construction and preserve the public JSON."""

import json
from dataclasses import FrozenInstanceError, replace
from inspect import signature
from pathlib import Path
from typing import get_type_hints

import pytest

from website_client import discovery_manifest
from website_client.browser import BrowserError
from website_client.discovery_manifest import merge_manifests
from website_client.discovery_manifest.records import Artifact, Confidence, Kind, Manifest, Protocol, Service, Source, Stage, Status
from website_client.discovery_manifest.wire_format import ExchangeJSON, ManifestJSON
from website_client.normalization import normalize_manifest


def example_manifest() -> ManifestJSON:
    """Return a discovery manifest dictionary with an OpenAPI service and its sample definition."""
    item = Artifact.create(
        "api.json",
        "openapi",
        (Path(__file__).resolve().parents[1] / "fixtures/openapi.json").read_text(),
        "external",
    )
    target = Service.create("openapi", "https://example.test", item.id)
    return Manifest.create((item,), (target,)).to_dict()


def test_artifact_class_accepts_strings_and_preserves_saved_json() -> None:
    """The class accepts strings and manifest JSON retains the document and its service reference."""
    expected_locations = ("https://example.test/definition",)
    expected_content = '{\n  "openapi": "3.1.0"\n}'

    document = Artifact.create("api.json", "openapi", expected_content, "external", locations=expected_locations)

    target = Service.create("openapi", "https://example.test", document.id)
    serialized = Manifest.create((document,), (target,)).to_dict()
    restored = Manifest.from_dict(serialized)

    assert isinstance(document, Artifact), f"Expected an Artifact record, got {type(document).__name__}"
    assert document.kind is Kind.OPENAPI, "The record must store the resolved Kind member"
    assert document.provenance.source is Source.EXTERNAL, "The provenance must store the resolved Source member"
    assert document.content == expected_content, "The record must retain the exact input text"
    assert restored.artifacts == (document,), "Reading the manifest must restore the original document record"
    assert serialized["services"][0]["schemaArtifact"] == document.id, "The saved service must reference the record's ID"
    assert serialized["artifacts"][0]["provenance"]["locations"] == list(expected_locations), "Saved provenance must retain the source URL"


def test_factory_type_hints_resolve_the_public_record_types() -> None:
    """Runtime reflection resolves the two record types and the string inputs their class methods accept."""
    expected_manifest_inputs = {"artifacts": tuple[Artifact, ...], "services": tuple[Service, ...]}

    manifest_hints = get_type_hints(Manifest.create)
    artifact_hints = get_type_hints(Artifact.create)
    service_hints = get_type_hints(Service.create)

    assert artifact_hints["kind"] == Kind | str, "Artifact.create() must expose the enum and string kinds"
    assert artifact_hints["source"] == Source | str, "Artifact.create() must expose the enum and string sources"
    assert service_hints["protocol"] == Protocol | str, "Service.create() must expose the enum and string protocols"
    assert service_hints["confidence"] == Confidence | str, "Service.create() must expose the enum and string confidence values"
    for parameter, expected_type in expected_manifest_inputs.items():
        assert manifest_hints[parameter] == expected_type, f"Manifest.create() must resolve the record type for {parameter}"


def test_service_class_accepts_strings_and_preserves_saved_json() -> None:
    """Saving and reading a manifest preserves its canonical service and empty operation list."""
    expected_endpoint = "https://example.test/graphql"
    original_endpoint = "https://EXAMPLE.test:443/graphql"

    target = Service.create("graphql", original_endpoint, confidence="external")
    serialized = Manifest.create(services=(target,)).to_dict()
    restored = Manifest.from_dict(serialized)

    assert isinstance(target, Service), f"Expected a Service record, got {type(target).__name__}"
    assert target.protocol is Protocol.GRAPHQL, "The record must store the resolved Protocol member"
    assert target.confidence is Confidence.EXTERNAL, "The record must store the resolved Confidence member"
    assert target.endpoint == expected_endpoint, "The Service must store the canonical endpoint"
    assert target.operation_artifacts == (), "An unassigned Service must have no operation documents"
    assert serialized["services"][0]["operationArtifacts"] == [], "Saved JSON must include an empty operation list"
    assert restored.services == (target,), "Reading the manifest must restore the canonical service record"


def test_manifest_construction_uses_the_record_class() -> None:
    """The package exposes Manifest through records and removes the duplicate wrapper."""
    assert not hasattr(discovery_manifest, "new_bundle"), "Use Manifest.create() to construct discovery records"


def test_public_merge_accepts_only_manifest_records() -> None:
    """The package exports the typed merge and keeps its limits internal."""
    expected_parameters = ["manifests"]

    observed_parameters = list(signature(merge_manifests).parameters)

    assert observed_parameters == expected_parameters, "The merge signature must keep limits and producer details internal"
    assert not hasattr(discovery_manifest, "merge_bundles"), "Serialize merged records with Manifest.to_dict()"


def test_record_round_trip_preserves_optional_fields_and_source_bytes():
    """Parsing and serializing a discovery manifest preserves bytes and absent status."""
    raw = example_manifest()

    parsed = Manifest.from_dict(raw)

    assert parsed.to_dict() == raw
    assert parsed.stage is Stage.DISCOVERY
    assert parsed.services[0].protocol is Protocol.OPENAPI
    assert parsed.services[0].status is None
    assert "status" not in parsed.to_dict()["services"][0]


def test_parsed_records_do_not_share_mutable_input_or_output_data():
    """Mutating source or serialized dictionaries cannot change parsed provenance."""
    raw = example_manifest()

    parsed = Manifest.from_dict(raw)
    raw["artifacts"][0]["provenance"]["producers"][0]["name"] = "changed"
    serialized = parsed.to_dict()
    serialized["artifacts"][0]["provenance"]["producers"].clear()

    assert parsed.artifacts[0].provenance.producers[0].name == "website-client"
    assert parsed.to_dict()["artifacts"][0]["provenance"]["producers"]


def test_records_and_nested_collections_are_immutable():
    """Records reject field assignment and nested collections reject appending."""
    parsed = Manifest.from_dict(example_manifest())

    with pytest.raises(FrozenInstanceError):
        parsed.artifacts[0].content = "changed"
    with pytest.raises(FrozenInstanceError):
        parsed.artifacts[0].provenance.producers[0].name = "changed"
    with pytest.raises(AttributeError):
        parsed.artifacts[0].provenance.locations.append("https://other.test/")


def test_direct_construction_rejects_plain_protocol_strings():
    """Constructing a service with a string protocol raises a field error."""
    with pytest.raises(BrowserError, match="Service.protocol"):
        Service(
            "api",
            "openapi",
            "https://example.test/",
            None,
            (),
            Manifest.from_dict(example_manifest()).services[0].confidence,
        )


def test_replacement_revalidates_hash_and_nested_collection_types():
    """Replacing record fields rejects stale hashes and mutable nested values."""
    document = Manifest.from_dict(example_manifest()).artifacts[0]

    with pytest.raises(BrowserError, match="hash"):
        replace(document, content="tampered")
    with pytest.raises(BrowserError, match="Provenance.locations"):
        replace(document.provenance, locations=[])
    with pytest.raises(BrowserError, match="Artifact.provenance"):
        replace(document, provenance=document.provenance.to_dict())


def test_direct_service_replacement_rejects_invalid_status_and_endpoint():
    """Replacing service fields rejects string statuses and noncanonical endpoints."""
    target = Manifest.from_dict(example_manifest()).services[0]

    with pytest.raises(BrowserError, match="Service.status"):
        replace(target, status="ready")
    with pytest.raises(BrowserError):
        replace(target, endpoint="https://EXAMPLE.test:443/")


def test_record_manifest_checks_cross_document_references_and_boolean_versions():
    """Manifest replacements reject missing artifact references and boolean versions."""
    parsed = Manifest.from_dict(example_manifest())

    with pytest.raises(BrowserError, match="missing artifact"):
        replace(parsed, services=(replace(parsed.services[0], schema_artifact="absent"),))
    with pytest.raises(BrowserError, match="Manifest.version"):
        replace(parsed, version=True)


def test_document_parser_checks_content_hash_after_structural_validation():
    """An otherwise valid artifact with changed content fails its hash check."""
    raw = example_manifest()["artifacts"][0]
    raw["content"] = "changed without updating the hash"

    with pytest.raises(BrowserError, match="hash"):
        Artifact.from_dict(raw)


def test_typed_normalization_round_trips_all_metadata_and_is_idempotent() -> None:
    """Normalization preserves metadata, round-trips, and leaves discovery input unchanged."""
    original = Manifest.from_dict(example_manifest())

    normalized = normalize_manifest(original)

    assert normalized.services, "Normalization must retain the service from the discovery manifest."
    service = normalized.services[0]
    assert service.status is Status.READY, f"Expected the supported service {service.id} to be ready, got {service.status!r}."
    assert normalized.normalization is not None, "The result must include normalization metadata."
    assert normalized.normalization.policy_version == 1, "Normalization must record policy version 1."
    assert normalized.source_manifests, "Normalization must record where the discovery manifest came from."
    source_producer = normalized.source_manifests[0].producer
    assert source_producer == original.producer, f"Expected the source manifest producer to be {original.producer!r}, got {source_producer!r}."

    restored = Manifest.from_dict(normalized.to_dict())
    renormalized = normalize_manifest(normalized)

    assert restored == normalized, "Saving and reading the normalized manifest must preserve every field."
    assert renormalized == normalized, "Normalizing the same manifest again must preserve its fields and source references."
    assert original.stage is Stage.DISCOVERY, "Normalization must leave the original discovery manifest at the discovery stage."


def test_typed_core_requires_the_validated_boundary():
    """Typed normalization rejects a dictionary instead of a validated manifest."""
    with pytest.raises(BrowserError, match="validated Manifest"):
        normalize_manifest(example_manifest())


def test_typed_merging_preserves_immutable_inputs_and_combines_provenance():
    """Merging records combines source locations without changing either input."""
    from website_client.discovery_manifest.merging import merge_manifests

    first = Manifest.from_dict(example_manifest())
    evidence = replace(
        first.artifacts[0],
        provenance=replace(first.artifacts[0].provenance, locations=("https://source.test/",)),
    )
    second = replace(first, artifacts=(evidence,))

    merged = merge_manifests((first, second))

    assert merged.artifacts[0].provenance.locations == ("https://source.test/",)
    assert first.artifacts[0].provenance.locations == ()
    assert Manifest.from_dict(merged.to_dict()) == merged


def test_typed_merge_requires_records_and_single_input_keeps_metadata():
    """Merging one record preserves metadata while dictionary inputs are rejected."""
    from website_client.discovery_manifest.merging import merge_manifests

    manifest = normalize_manifest(Manifest.from_dict(example_manifest()))

    merged = merge_manifests((manifest,))

    assert merged == manifest

    with pytest.raises(BrowserError, match="validated Manifest"):
        merge_manifests((example_manifest(),))


def test_typed_factories_reject_mutable_or_mislabelled_inputs():
    """Record factories reject mutable locations, string operations, and empty timestamps."""
    from website_client.discovery_manifest.records import Kind, Source

    with pytest.raises(BrowserError, match="Provenance.locations"):
        Artifact.create("api.json", Kind.REPORT, "{}", Source.EXTERNAL, locations=[])
    with pytest.raises(BrowserError, match="Service.operation_artifacts"):
        Service.create(Protocol.GRAPHQL, "https://example.test/graphql", operations="abc")
    with pytest.raises(BrowserError):
        Manifest.create(created_at="")


def test_merge_rejects_colliding_document_ids_with_different_valid_hashes():
    """Different valid content sharing an artifact ID makes merging fail."""
    from website_client.discovery_manifest import sha256
    from website_client.discovery_manifest.merging import merge_manifests

    first = Manifest.from_dict(example_manifest())
    different = "a different source document"
    collision = replace(first.artifacts[0], content=different, sha256=sha256(different))
    second = replace(first, artifacts=(collision,))

    with pytest.raises(BrowserError, match="Conflicting artifact IDs"):
        merge_manifests((first, second))


def test_merge_uses_published_evidence_for_equal_bytes_without_mutating_inputs():
    """Published confidence wins in either input order without changing inferred input."""
    from website_client.discovery_manifest.merging import merge_manifests
    from website_client.discovery_manifest.records import Confidence

    published = Manifest.from_dict(example_manifest())
    inferred = replace(
        published,
        services=(replace(published.services[0], confidence=Confidence.INFERRED),),
    )
    for inputs in ((inferred, published), (published, inferred)):
        merged = merge_manifests(inputs)
        assert merged.services[0].confidence is Confidence.EXTERNAL
    assert inferred.services[0].confidence is Confidence.INFERRED


def test_merge_clears_computed_schema_selection_on_records():
    """Merging clears computed service state so normalization can recompute readiness."""
    from website_client.discovery_manifest.merging import merge_manifests

    original = Manifest.from_dict(example_manifest())

    normalized = normalize_manifest(original)
    merged = merge_manifests((normalized, original))
    target = merged.services[0]

    assert target.schema_artifact == original.services[0].schema_artifact
    assert target.source_schema_artifact is None
    assert target.status is None
    assert normalized.services[0].status is Status.READY
    assert normalize_manifest(merged).services[0].status is Status.READY


def test_capture_transport_and_api_selection_exchange_records(tmp_path: Path) -> None:
    """Captured records survive file transport and select a ready typed OpenAPI service.

    Args:
        tmp_path: Directory in which to save the captured manifest.
    """
    from website_client.discovery import Discovery
    from website_client.discovery_manifest.transport import read_manifest, write_manifest
    from website_client.manifest_capture import capture_manifest
    from website_client.normalization import select_service

    spec = json.loads((Path(__file__).resolve().parents[1] / "fixtures/openapi.json").read_text())
    spec["servers"] = [{"url": "https://example.test/"}]
    content = json.dumps(spec)

    captured = capture_manifest(Discovery(), {"openapi-downloaded-0001.json": content})

    assert isinstance(captured, Manifest), "Browser capture must return a Manifest so it can be written directly."
    assert captured.artifacts, "The exported OpenAPI definition must be present in the captured manifest."
    assert isinstance(captured.artifacts[0], Artifact), "The captured document must be an Artifact record."

    saved = tmp_path / "manifest.json"
    write_manifest(captured, saved)
    restored = read_manifest(saved)

    assert restored == captured, "The saved manifest must restore the same capture record."

    target = select_service(normalize_manifest(restored))

    assert isinstance(target, Service), "Selection must return a Service record for the captured API."
    assert target.protocol is Protocol.OPENAPI, "The selected service must preserve the OpenAPI protocol of the captured definition."
    assert target.status is Status.READY, "The captured OpenAPI definition must be ready for generation after normalization."


def test_legacy_services_round_trip_without_inventing_counts() -> None:
    """Services from before exchange inventories retain their exact serialized fields."""
    # Older files omit the list entirely, so preserve that distinction from zero.
    legacy = example_manifest()
    restored = Manifest.from_dict(legacy)

    # Check both the Python count and the serialized record.
    (service,) = restored.services
    assert service.observation_count is None, f"Expected an unknown count, got {service.observation_count}"
    assert restored.to_dict() == legacy, "Reading a legacy manifest must not add an inventory"


def test_exchange_ids_and_har_references_round_trip() -> None:
    """Reading and saving a valid exchange preserves its ID and HAR source."""
    # A source must survive the JSON boundary with its original exchange.
    manifest = _manifest_with_har()
    (service,) = manifest["services"]
    service["exchanges"] = [{"id": "a" * 64, "sourceArtifacts": ["har"]}]

    # Compare every saved field, including the HAR reference.
    restored = Manifest.from_dict(manifest)
    serialized = restored.to_dict()
    assert serialized == manifest, "Saving and reading a service must preserve its HAR references"


def _manifest_with_har() -> ManifestJSON:
    """Return a valid manifest whose schema and capture use the IDs referenced by the validation cases."""
    # Use short IDs to make broken references obvious in each test case.
    manifest = example_manifest()
    (schema,) = manifest["artifacts"]
    (service,) = manifest["services"]
    schema["id"] = "schema"
    service["schemaArtifact"] = schema["id"]

    # The capture is the only valid source for an exchange.
    har = Artifact.create("source.har", "har", "{}", "captured")
    har_document = har.to_dict()
    har_document["id"] = "har"
    manifest["artifacts"].append(har_document)
    return manifest


@pytest.mark.parametrize(
    ("invalid_exchanges", "expected_error"),
    [
        pytest.param([{"id": "a" * 64, "sourceArtifacts": ["har"]}] * 2, "Duplicate exchange ID", id="duplicate-exchange"),
        pytest.param([{"id": "invalid", "sourceArtifacts": ["har"]}], "Invalid discovery manifest", id="invalid-digest"),
        pytest.param([{"id": "a" * 64, "sourceArtifacts": []}], "Invalid discovery manifest", id="empty-sources"),
        pytest.param([{"id": "a" * 64, "sourceArtifacts": ["har", "har"]}], "Invalid discovery manifest", id="duplicate-source"),
        pytest.param([{"id": "a" * 64, "sourceArtifacts": ["missing"]}], "existing HAR", id="missing-source"),
        pytest.param([{"id": "a" * 64, "sourceArtifacts": ["schema"]}], "existing HAR", id="non-har-source"),
        pytest.param([{"id": "a" * 64, "sourceArtifacts": ["har", "schema"]}], "existing HAR", id="mixed-source-kinds"),
        pytest.param(
            [{"id": "a" * 64, "sourceArtifacts": ["har"]}, {"id": "b" * 64, "sourceArtifacts": ["missing"]}],
            "existing HAR",
            id="missing-source-after-valid-exchange",
        ),
    ],
)
def test_invalid_exchange_ids_and_har_references_are_rejected(invalid_exchanges: list[ExchangeJSON], expected_error: str) -> None:
    """Verify the reader rejects each invalid inventory for the intended reason.

    Args:
        invalid_exchanges: Malformed exchanges or source references in an otherwise valid service.
        expected_error: Diagnostic fragment identifying the violated constraint.
    """
    # Change only the exchange list to isolate the failure.
    manifest = _manifest_with_har()
    (service,) = manifest["services"]
    service["exchanges"] = invalid_exchanges

    # A different validation failure would obscure a missed source check.
    with pytest.raises(BrowserError, match=expected_error):
        Manifest.from_dict(manifest)
