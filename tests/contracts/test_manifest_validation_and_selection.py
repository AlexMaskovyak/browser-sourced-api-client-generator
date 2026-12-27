"""Validate records, merge evidence and determine which services can generate a client."""

import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from tests.support.api_manifests import FIXTURES, graphql_manifest, openapi_manifest
from website_client.browser import BrowserError
from website_client.definitions import openapi_document
from website_client.discovery_manifest import digest, encoded, merge_manifests, read_manifest, write_manifest
from website_client.discovery_manifest.records import Artifact, Manifest, Producer, Protocol, Service, Source, Stage, Status
from website_client.normalization import normalize_manifest, select_service


def test_endpoint_identity_normalizes_default_port_and_hostname() -> None:
    """Equivalent hostnames and default ports produce the same canonical service."""
    first = Service.create("graphql", "https://EXAMPLE.test:443/graphql")
    second = Service.create("graphql", "https://example.test/graphql")

    assert first == second
    assert Service.create("openapi", "https://example.test").endpoint.endswith("/")


def test_provenance_cycles_are_rejected() -> None:
    """Mutually derived artifacts make manifest validation reject the cycle."""
    value = graphql_manifest().to_dict()
    first, second = value["artifacts"]
    first["provenance"]["derivedFrom"] = [second["id"]]
    second["provenance"]["derivedFrom"] = [first["id"]]

    with pytest.raises(BrowserError, match="cycle"):
        Manifest.from_dict(value)


def test_manifest_rejects_malformed_source_timestamp() -> None:
    """Decoded manifests with malformed creation timestamps fail validation before use."""
    manifest_json = graphql_manifest().to_dict()
    manifest_json["createdAt"] = "not a timestamp"

    with pytest.raises(BrowserError, match="Invalid discovery manifest"):
        Manifest.from_dict(manifest_json)


def test_merge_uses_timestamp_instant_instead_of_timezone_text_order() -> None:
    """Merging selects the later instant even when timezone text sorts differently."""
    first, second = graphql_manifest().to_dict(), graphql_manifest().to_dict()
    first["createdAt"] = "2026-11-01T01:00:00+02:00"
    second["createdAt"] = "2026-11-01T00:00:00Z"

    expected_timestamp = "2026-11-01T00:00:00+00:00"
    inputs = (Manifest.from_dict(first), Manifest.from_dict(second))

    merged = merge_manifests(inputs)
    saved = merged.to_dict()

    assert saved["createdAt"] == expected_timestamp, f"Expected the latest timestamp in UTC, got {saved['createdAt']}"


def test_producer_readiness_is_recomputed() -> None:
    """Normalization blocks an unsupported producer readiness claim and selection fails."""
    value = graphql_manifest(schema=False, operations=False).to_dict()
    value["stage"] = "normalized"
    value["services"][0]["status"] = "ready"

    normalized = normalize_manifest(Manifest.from_dict(value))

    assert normalized.services[0].status is Status.BLOCKED, "Normalization must block a claimed-ready GraphQL service with no definition or operations."

    with pytest.raises(BrowserError):
        select_service(normalized)


@pytest.mark.parametrize("version", [True, 2, "1", 1.0])
def test_unsupported_versions_are_rejected(version: bool | int | str | float) -> None:
    """Each unsupported version value fails manifest validation.

    Args:
        version: Invalid value to use in the manifest version field.
    """
    manifest_json = openapi_manifest().to_dict()
    manifest_json["version"] = version

    with pytest.raises(BrowserError, match="version"):
        Manifest.from_dict(manifest_json)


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
def test_invalid_manifests_are_rejected(change: str) -> None:
    """Each malformed hash, reference, ID, field, name, or endpoint is rejected.

    Args:
        change: The invalid field or reference to introduce.
    """
    manifest_json = openapi_manifest().to_dict()
    if change == "hash":
        manifest_json["artifacts"][0]["content"] += "changed"
    elif change == "missing-reference":
        manifest_json["services"][0]["schemaArtifact"] = "missing"
    elif change == "duplicate-id":
        manifest_json["artifacts"].append(copy.deepcopy(manifest_json["artifacts"][0]))
    elif change == "unknown-field":
        manifest_json["loadFromPath"] = "/private/file"
    elif change == "unsafe-name":
        manifest_json["artifacts"][0]["name"] = "../../outside"
    else:
        manifest_json["services"][0]["endpoint"] = "https://user:secret@example.test"
    with pytest.raises(BrowserError):
        Manifest.from_dict(manifest_json)


def test_manifest_transport_is_private_self_contained_and_exclusive(tmp_path: Path) -> None:
    """Transport writes private readable files and refuses to overwrite existing output.

    Args:
        tmp_path: Directory for the manifest file.
    """
    original = graphql_manifest()
    output = tmp_path / "manifest.json"

    write_manifest(original, output)

    assert read_manifest(tmp_path) == original, "Reading the directory must find manifest.json and restore the original manifest."
    assert output.stat().st_mode & 0o777 == 0o600, "The manifest file must grant read and write access only to its owner."
    with pytest.raises(BrowserError):
        write_manifest(original, output)
    assert read_manifest(output) == original, "A rejected overwrite must preserve the original manifest."


def test_normalization_is_idempotent_and_preserves_source_artifacts() -> None:
    """Repeated normalization preserves source evidence and reports ready operations."""
    source = graphql_manifest()

    first = normalize_manifest(source)

    assert encoded(first.to_dict()) == encoded(normalize_manifest(first).to_dict()), "Normalizing a second time must produce identical canonical JSON."
    assert source.stage is Stage.DISCOVERY, "Normalization must leave the input at the discovery stage."
    assert first.services[0].status is Status.READY, "A GraphQL service with a schema and matching operations must be ready."
    assert first.services[0].operation_names == ("CreateItem", "GetItem"), "The normalized service must list both CreateItem and GetItem in order."
    source_artifacts = {item.id: item for item in source.artifacts}
    normalized_artifacts = {item.id: item for item in first.artifacts}
    for artifact_id, expected_artifact in source_artifacts.items():
        actual_artifact = normalized_artifacts[artifact_id]
        assert actual_artifact == expected_artifact, f"Normalization must preserve the original document {artifact_id}."


def test_external_schema_producer_completes_a_capture() -> None:
    """An independent schema completes captured operations while retaining both sources."""
    walk = graphql_manifest(schema=False)
    upstream = replace(graphql_manifest(operations=False), producer=Producer("independent-schema-registry", "2026-11"))

    expected_source_hashes = {digest(walk.to_dict()), digest(upstream.to_dict())}
    inputs = (walk, upstream)

    normalized = normalize_manifest(merge_manifests(inputs))

    selected = normalized.services[0]
    actual_source_hashes = {item.sha256 for item in normalized.source_manifests or ()}
    assert selected.status is Status.READY, f"Expected a ready service, got {selected.status}"
    assert actual_source_hashes >= expected_source_hashes, f"Missing source digests: {expected_source_hashes - actual_source_hashes}"
    assert len(selected.operation_artifacts) == 1, "The merged service must retain its one captured operation document"


@pytest.mark.parametrize("reverse", [False, True])
def test_merge_published_schema_replaces_previously_normalized_inference(reverse: bool) -> None:
    """Published schemas replace normalized inference regardless of merge order.

    Args:
        reverse: Merge the published source first when true.
    """
    inferred = normalize_manifest(openapi_manifest(inferred=True))
    published = openapi_manifest()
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
    first, second = graphql_manifest().to_dict(), graphql_manifest().to_dict()
    first["createdAt"] = "2026-10-31T00:00:00Z"
    second["createdAt"] = "2026-11-01t00:00:00z"

    expected_timestamp = "2026-11-01T00:00:00+00:00"
    inputs = (Manifest.from_dict(first), Manifest.from_dict(second))

    merged = merge_manifests(inputs)
    saved = merged.to_dict()

    assert saved["createdAt"] == expected_timestamp, f"Expected the latest timestamp in UTC, got {saved['createdAt']}"


def test_conflicting_inferred_schemas_do_not_depend_on_input_order() -> None:
    """Different inferred schemas are rejected in either merge order."""
    first, second = openapi_manifest(inferred=True).to_dict(), openapi_manifest(inferred=True).to_dict()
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


def test_operations_are_not_bound_by_schema_similarity() -> None:
    """A similar service without associated operations remains blocked."""
    manifest = graphql_manifest()
    original_service = manifest.services[0]
    other = replace(original_service, id="other-api", endpoint="https://other.test/graphql", operation_artifacts=())
    manifest = replace(manifest, services=(original_service, other))

    normalized = normalize_manifest(manifest)

    assert normalized.services[0].status is Status.READY, "The original service with assigned operations must be ready."
    assert normalized.services[1].status is Status.BLOCKED, "A similar service with no assigned operations must stay blocked."


def test_multiple_ready_services_require_selection() -> None:
    """Multiple ready services require an explicit ID before GraphQL can be selected."""
    rest = openapi_manifest()
    graphql = graphql_manifest()
    graph_service_id = graphql.services[0].id

    normalized = normalize_manifest(merge_manifests((rest, graphql)))

    with pytest.raises(BrowserError, match="--service"):
        select_service(normalized)
    selected = select_service(normalized, graph_service_id)
    assert selected.protocol is Protocol.GRAPHQL, f"Expected the selected GraphQL service, got {selected.protocol}"


def test_inferred_contract_requires_explicit_acceptance() -> None:
    """Inferred contracts require explicit acceptance before service selection succeeds."""
    normalized = normalize_manifest(openapi_manifest(inferred=True))

    assert normalized.services[0].status is Status.REVIEW_REQUIRED, "The inferred service must require review before generation."
    with pytest.raises(BrowserError):
        select_service(normalized, normalized.services[0].id)
    accepted = select_service(normalized, allow_inferred=True)

    assert accepted.status is Status.REVIEW_REQUIRED, "Explicit acceptance must select the inferred service while preserving its review-required status."


def test_conflicting_operations_block_one_service_without_discarding_evidence() -> None:
    """Conflicting operations block their service while preserving the conflicting artifact."""
    manifest = graphql_manifest()
    conflict = Artifact.create(
        "conflict.graphql",
        "graphql-operations",
        "query GetItem($id: ID!) { item(id: $id) { id } }",
        "frontend",
    )
    original_service = manifest.services[0]
    service = replace(original_service, operation_artifacts=original_service.operation_artifacts + (conflict.id,))
    manifest = replace(manifest, artifacts=manifest.artifacts + (conflict,), services=(service,))

    normalized = normalize_manifest(manifest)

    blocked_service = normalized.services[0]
    assert blocked_service.status is Status.BLOCKED, "A conflicting operation must block generation."
    assert blocked_service.issues and "Conflicting" in blocked_service.issues[0], "The service must explain the conflict."
    assert conflict in normalized.artifacts, "Normalization must preserve the conflicting document."


def test_unbound_frontend_write_can_be_explicitly_associated() -> None:
    """Explicitly associating an unassigned frontend document makes its service ready."""
    manifest = graphql_manifest(operations=False)
    document = Artifact.create(
        "declared.graphql",
        "graphql-operations",
        (FIXTURES / "operations.graphql").read_text(),
        "frontend",
    )
    manifest = replace(manifest, artifacts=manifest.artifacts + (document,))
    service = manifest.services[0]

    incomplete = normalize_manifest(manifest)

    assert incomplete.normalization is not None, "The normalized manifest must report unassigned documents."
    assert document.id in incomplete.normalization.unassigned_artifacts, "The frontend document must remain unassigned."

    complete = normalize_manifest(manifest, bind_operations=[service.id + "=" + document.name])

    assert complete.services[0].status is Status.READY, "Assigning the operation document must make the service ready."
    assert complete.artifacts[1].provenance.source is Source.FRONTEND, "Assignment must preserve the document's source."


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


def test_conflicting_requirements_identify_only_disputed_fields() -> None:
    """Competing published schemas identify the changed requirement without printing examples."""
    # Change one requirement while keeping the existing route and response.
    original = openapi_manifest()
    (original_schema,) = original.artifacts
    (original_service,) = original.services
    definition = json.loads(original_schema.content)
    read_item = definition["paths"]["/items/{item_id}"]["get"]
    success = read_item["responses"]["200"]
    response_schema = success["content"]["application/json"]["schema"]
    response_schema["required"] = ["id"]
    response_schema["example"] = {"name": "private-sample"}

    # Compare the YAML revision against the original JSON in both orders.
    yaml_definition = yaml.safe_dump(definition)
    revised_schema = Artifact.create("other.yaml", "openapi", yaml_definition, "external")
    revised_service = replace(original_service, schema_artifact=revised_schema.id)
    revised = Manifest.create((revised_schema,), (revised_service,))

    for inputs in ((original, revised), (revised, original)):
        with pytest.raises(BrowserError, match=r"Disputed required fields: name$") as failure:
            merge_manifests(inputs)

        message = str(failure.value)
        assert "private-sample" not in message, "The conflict diagnostic must omit example values"


@pytest.mark.parametrize("property_name", [None, "default", "x-label"], ids=["required-only", "property-named-default", "extension-like-property"])
def test_schema_disputes_ignore_examples_and_preserve_required_names(property_name: str | None) -> None:
    """Report only genuine schema requirements in both merge orders.

    Args:
        property_name: Name of the containing property, or None for a bare required list.
    """
    # Give the examples their own conflicting requirements to detect accidental traversal.
    first = _required_field_manifest("id", "firstExample", property_name)
    second = _required_field_manifest("name", "secondExample", property_name)

    # Anchor the full list so extra names from the examples fail the test.
    for inputs in ((first, second), (second, first)):
        with pytest.raises(BrowserError, match=r"Disputed required fields: id, name$"):
            merge_manifests(inputs)


def _required_field_manifest(required: str, example_field: str, property_name: str | None) -> Manifest:
    """Return a validated OpenAPI service with one response requirement and a schema-shaped example.

    Args:
        required: Field name required by the real schema.
        example_field: Unrelated field name in the example.
        property_name: Name of the containing property, or None for a bare required list.
    """
    # Reuse the same published route and service so only the schemas compete.
    original = openapi_manifest()
    (artifact,) = original.artifacts
    (service,) = original.services
    definition = json.loads(artifact.content)
    operation = definition["paths"]["/items/{item_id}"]["get"]
    responses = operation["responses"]
    response = responses.pop("200")
    responses["default"] = response
    responses["x-preview"] = {"type": "object", "required": [example_field]}
    media = response["content"]["application/json"]

    # JSON Schema permits required names without an accompanying properties map.
    schema = {"required": [required]}
    if property_name is not None:
        schema["properties"] = {"id": {"type": "string"}, "name": {"type": "string"}}
        schema = {"type": "object", "properties": {property_name: schema}}
    schema["example"] = {"type": "object", "properties": {example_field: {}}, "required": [example_field]}
    media["schema"] = schema

    # Update the service reference to the modified document.
    content = json.dumps(definition)
    revised = Artifact.create("required.json", "openapi", content, "external")
    updated_service = replace(service, schema_artifact=revised.id)
    return Manifest.create((revised,), (updated_service,))


@pytest.mark.parametrize("name", [None, "links", "requestBody", "parameters"])
@pytest.mark.parametrize("version", ["3.0.3", "3.1.0"])
def test_link_values_never_supply_disputed_field_names(name: str | None, version: str) -> None:
    """Omit schema-shaped Link literals while comparing actual requirements.

    Args:
        name: Real property containing conflicting requirements, or None for unchanged real schemas.
        version: Dialect used to validate the Link values and the schemas.
    """
    first = _manifest_with_link("id", "syntheticFirst", name, version)
    second = _manifest_with_link("title", "syntheticSecond", name, version)
    expected = r"^Conflicting schemas for one service;"
    if name:
        expected = r"^Conflicting schemas for one service\. Disputed required fields: id, title$"

    # Check response links and reusable links in both manifest orders.
    for inputs in ((first, second), (second, first)):
        with pytest.raises(BrowserError, match=expected):
            merge_manifests(inputs)


def _manifest_with_link(required: str, marker: str, name: str | None, version: str) -> Manifest:
    """Return a manifest with Link literals shaped like schemas.

    Args:
        required: Genuine field requirement to put under the named property.
        marker: Synthetic value in Link data and, in 3.1, an unknown schema annotation.
        name: Property to hold the real schema, or None to retain the original schema.
        version: OpenAPI version used when checking the test document.
    """
    original = openapi_manifest()
    (artifact,) = original.artifacts
    (service,) = original.services
    definition = json.loads(artifact.content)
    definition["openapi"] = version
    operation = definition["paths"]["/items/{item_id}"]["get"]
    response = operation["responses"]["200"]

    # Link data can be arbitrary JSON, including objects that mimic schema structures.
    literal = {"schema": {"required": [marker]}}
    # The 3.0 validator accepts an object in a Link parameter as well as in its body.
    parameter = literal if version == "3.0.3" else "$response.body#/id"
    link = {"operationId": "create_item", "parameters": {"item_id": parameter}, "requestBody": literal}
    response["links"] = {"next": link}
    definition.setdefault("components", {})["links"] = {"schema": link}
    media = response["content"]["application/json"]
    if name:
        media["schema"] = {"properties": {name: {"required": [required]}}}
    if version == "3.1.0":
        # JSON Schema permits unknown annotations, including ones that look like Components.
        media["schema"]["schemas"] = {"custom": {"required": [marker]}}

    validated = openapi_document(definition)
    updated = Artifact.create("linked.json", "openapi", json.dumps(validated), "external")
    updated_service = replace(service, schema_artifact=updated.id)
    return Manifest.create((updated,), (updated_service,))


def test_schema_disputes_follow_header_names_and_embedded_content_schemas() -> None:
    """Report genuine requirements under an x-prefixed header and JSON string content."""
    original = openapi_manifest()
    (artifact,) = original.artifacts
    (service,) = original.services
    manifests = []
    for prefix in ("first", "second"):
        spec = json.loads(artifact.content)
        operation = spec["paths"]["/items/{item_id}"]["get"]
        response = operation["responses"]["200"]

        # Both locations are real schema positions, even though they resemble metadata.
        header_schema = {"required": [f"{prefix}HeaderField"]}
        response["headers"] = {"x-result": {"schema": header_schema}}
        media = response["content"]["application/json"]
        inner_schema = {"required": [f"{prefix}ContentField"]}
        media["schema"] = {"type": "string", "contentMediaType": "application/json", "contentSchema": inner_schema}

        validated = openapi_document(spec)
        updated = Artifact.create("actual.json", "openapi", json.dumps(validated), "external")
        updated_service = replace(service, schema_artifact=updated.id)
        manifests.append(Manifest.create((updated,), (updated_service,)))

    expected = r"Disputed required fields: firstContentField, firstHeaderField, secondContentField, secondHeaderField$"
    with pytest.raises(BrowserError, match=expected):
        merge_manifests(tuple(manifests))


@pytest.mark.parametrize("version", ["3.0.3", "3.1.0"])
def test_reusable_x_prefixed_responses_are_distinct_from_operation_extensions(version: str) -> None:
    """Report required fields in named reusable responses and skip response-map extensions.

    Args:
        version: OpenAPI version used to validate both response maps.
    """
    original = openapi_manifest()
    (artifact,) = original.artifacts
    (service,) = original.services
    manifests = []
    for genuine in ("id", "title"):
        spec = json.loads(artifact.content)
        spec["openapi"] = version
        operation = spec["paths"]["/items/{item_id}"]["get"]

        # The same key has different meanings in Components and in operation responses.
        required_schema = {"required": [genuine]}
        reusable = {"description": "Reusable response", "content": {"application/json": {"schema": required_schema}}}
        spec["components"] = {"responses": {"x-result": reusable}}
        extension_schema = {"required": [f"synthetic_{genuine}"]}
        operation["responses"]["x-result"] = {"content": {"application/json": {"schema": extension_schema}}}

        validated = openapi_document(spec)
        updated = Artifact.create("responses.json", "openapi", json.dumps(validated), "external")
        updated_service = replace(service, schema_artifact=updated.id)
        manifests.append(Manifest.create((updated,), (updated_service,)))

    with pytest.raises(BrowserError, match=r"Disputed required fields: id, title$"):
        merge_manifests(tuple(manifests))


@pytest.mark.parametrize(
    ("version", "reference_location"),
    [("3.0.3", "response"), ("3.0.3", "schema"), ("3.1.0", "schema")],
)
def test_schema_reference_siblings_only_count_where_the_dialect_applies_them(version: str, reference_location: str) -> None:
    """Ignore 3.0 Reference Object siblings and keep real 3.1 Schema Object siblings.

    Args:
        version: OpenAPI dialect deciding whether a Schema Object can combine a reference and required fields.
        reference_location: Use a reference in the response object or its body schema.
    """
    manifests = []
    for required in ("id", "title"):
        original = openapi_manifest()
        (artifact,) = original.artifacts
        (service,) = original.services
        spec = json.loads(artifact.content)
        spec["openapi"] = version
        spec["components"] = {"schemas": {"Base": {"type": "object"}}, "responses": {"Base": {"description": "An item"}}}
        response_schema = {"required": [required]}
        response = {"content": {"application/json": {"schema": response_schema}}}
        if reference_location == "response":
            response["$ref"] = "#/components/responses/Base"
        else:
            response["description"] = "An item"
            response_schema["$ref"] = "#/components/schemas/Base"
        operation = spec["paths"]["/items/{item_id}"]["get"]
        operation["responses"]["200"] = response

        validated = openapi_document(spec)
        updated = Artifact.create("references.json", "openapi", json.dumps(validated), "external")
        updated_service = replace(service, schema_artifact=updated.id)
        manifests.append(Manifest.create((updated,), (updated_service,)))

    expected = r"^Conflicting schemas for one service;"
    if version == "3.1.0":
        expected = r"Disputed required fields: id, title$"
    with pytest.raises(BrowserError, match=expected):
        merge_manifests(tuple(manifests))


@pytest.mark.parametrize(
    ("location", "ambiguous", "expected"),
    [
        ("response", False, r"Disputed required fields: id, title$"),
        ("encoding", False, r"Disputed required fields: id, title$"),
        ("response", True, r"^Conflicting schemas for one service;"),
        ("components", False, r"^Conflicting schemas for one service;"),
        ("properties", False, r"^Conflicting schemas for one service;"),
    ],
)
def test_schema_disputes_pair_only_unambiguous_http_header_names(location: str, ambiguous: bool, expected: str) -> None:
    """Compare HTTP header names without folding named components or properties.

    Args:
        location: Header set or case-sensitive declaration map to compare.
        ambiguous: Include both header spellings in the first definition when true.
        expected: Diagnostic pattern for a real dispute or a conflict without comparable requirements.
    """
    first = _manifest_with_cased_schema("x-result", "id", location, ambiguous=ambiguous)
    second = _manifest_with_cased_schema("X-Result", "title", location)

    for inputs in ((first, second), (second, first)):
        with pytest.raises(BrowserError, match=expected):
            merge_manifests(inputs)


def _manifest_with_cased_schema(name: str, required: str, location: str, *, ambiguous: bool = False) -> Manifest:
    """Return a manifest with a case-variant declaration at one schema location.

    Args:
        name: Header, reusable component, or property spelling.
        required: Field name required by the declaration's schema.
        location: Response, encoding, components, or property map.
        ambiguous: Also include the uppercase header spelling, default false.
    """
    original = openapi_manifest()
    (artifact,) = original.artifacts
    (service,) = original.services
    spec = json.loads(artifact.content)
    get_item = spec["paths"]["/items/{item_id}"]["get"]
    response = get_item["responses"]["200"]
    required_schema = {"required": [required]}
    headers = {name: {"schema": required_schema}}
    if ambiguous:
        headers["X-Result"] = {"schema": {"required": ["ambiguousField"]}}

    if location == "response":
        response["headers"] = headers
    elif location == "components":
        spec["components"] = {"headers": headers}
    elif location == "encoding":
        upload = spec["paths"]["/items"]["post"]
        media = {"schema": {"properties": {"file": {"type": "string"}}}, "encoding": {"file": {"headers": headers}}}
        upload["requestBody"]["content"] = {"multipart/form-data": media}
    else:
        response["content"]["application/json"]["schema"] = {"properties": {name: required_schema}}

    validated = openapi_document(spec)
    updated = Artifact.create("cased.json", "openapi", json.dumps(validated), "external")
    updated_service = replace(service, schema_artifact=updated.id)
    return Manifest.create((updated,), (updated_service,))


@pytest.mark.parametrize("changed", (None, "header", "query", "query-case"))
def test_parameter_disputes_follow_location_and_name_in_either_order(changed: str | None) -> None:
    """Compare reordered declarations with the same name in different request locations.

    Args:
        changed: Parameter change to test, or None for ordering alone.
            Use query-case to change a query name and its requirement together.
    """
    original = openapi_manifest()
    (artifact,) = original.artifacts
    (service,) = original.services
    manifests = []
    for reordered in (False, True):
        spec = json.loads(artifact.content)
        operation = spec["paths"]["/items"]["post"]

        # Both locations use the same spelling, but only HTTP headers fold case.
        header_name = "X-FILTER" if reordered else "x-filter"
        changes_header_requirement = reordered and changed == "header"
        changes_query_name = reordered and changed == "query-case"
        changes_query_requirement = reordered and changed in {"query", "query-case"}
        header_required = "changedHeader" if changes_header_requirement else "originalHeader"
        query_name = "X-FILTER" if changes_query_name else "x-filter"
        query_required = "changedQuery" if changes_query_requirement else "originalQuery"
        header = {"in": "header", "name": header_name, "schema": {"required": [header_required]}}
        query = {"in": "query", "name": query_name, "schema": {"required": [query_required]}}
        operation["parameters"] = [query, header] if reordered else [header, query]

        validated = openapi_document(spec)
        updated = Artifact.create("parameters.json", "openapi", json.dumps(validated), "external")
        updated_service = replace(service, schema_artifact=updated.id)
        manifests.append(Manifest.create((updated,), (updated_service,)))

    expected_by_location = {
        None: r"^Conflicting schemas for one service;",
        "header": r"Disputed required fields: changedHeader, originalHeader$",
        "query": r"Disputed required fields: changedQuery, originalQuery$",
        "query-case": r"^Conflicting schemas for one service;",
    }
    expected = expected_by_location[changed]
    for inputs in (tuple(manifests), tuple(reversed(manifests))):
        with pytest.raises(BrowserError, match=expected):
            merge_manifests(inputs)


@pytest.mark.parametrize("keyword", ("anyOf", "allOf", "oneOf"))
@pytest.mark.parametrize(
    ("original_names", "revised_names", "expected"),
    [
        (("one", "two"), ("two", "one"), r"^Conflicting schemas for one service; select or rename the producer's service\.$"),
        (("one", "two"), ("two", "three"), r"Disputed required fields: one, three$"),
        (("one", "two"), ("three", "four"), r"^Conflicting schemas for one service; select or rename the producer's service\.$"),
        (("one", "one", "two"), ("two", "two", "one"), r"^Conflicting schemas for one service; select or rename the producer's service\.$"),
    ],
    ids=("reordered", "one-unmatched-pair", "ambiguous", "duplicate-redistribution"),
)
def test_composition_disputes_compare_only_unambiguous_schema_branches(
    keyword: str,
    original_names: tuple[str, ...],
    revised_names: tuple[str, ...],
    expected: str,
) -> None:
    """Report a dispute only when unordered branch comparison supplies a single pair.

    Args:
        keyword: JSON Schema composition keyword whose branch order is immaterial.
        original_names: Required names listed in the original branch order.
        revised_names: Required names listed in the revised branch order.
        expected: Diagnostic for the corresponding merge conflict.
    """
    original = _manifest_with_schema_array(keyword, original_names)
    revised = _manifest_with_schema_array(keyword, revised_names)

    for inputs in ((original, revised), (revised, original)):
        with pytest.raises(BrowserError, match=expected):
            merge_manifests(inputs)


def _manifest_with_schema_array(keyword: str, names: tuple[str, ...]) -> Manifest:
    """Return a published schema with one object requirement per array entry.

    Args:
        keyword: Composition keyword or ordered prefixItems in the response schema.
        names: Required field name for each branch or tuple position.
    """
    original = openapi_manifest()
    (artifact,) = original.artifacts
    (service,) = original.services
    spec = json.loads(artifact.content)
    read_item = spec["paths"]["/items/{item_id}"]["get"]
    response = read_item["responses"]["200"]
    media = response["content"]["application/json"]

    # Keep the rest of the document fixed so it cannot account for a diagnostic.
    branches = [{"type": "object", "required": [name]} for name in names]
    media["schema"] = {keyword: branches}
    validated = openapi_document(spec)
    updated = Artifact.create("composition.json", "openapi", json.dumps(validated), "external")
    updated_service = replace(service, schema_artifact=updated.id)
    return Manifest.create((updated,), (updated_service,))


def test_prefix_items_disputes_keep_tuple_positions() -> None:
    """Swapping required fields at tuple positions remains a real schema dispute."""
    original = _manifest_with_schema_array("prefixItems", ("one", "two"))
    reversed_tuple = _manifest_with_schema_array("prefixItems", ("two", "one"))

    with pytest.raises(BrowserError, match=r"Disputed required fields: one, two$"):
        merge_manifests((original, reversed_tuple))
