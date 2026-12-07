"""Verify CLI generation when a saved REST or GraphQL service is blocked."""

import json
from pathlib import Path

import pytest
from graphql import strip_ignored_characters

from tests.support.api_bundles import FIXTURES, openapi_bundle
from website_client.bundle_capture import capture_manifest
from website_client.cli import main
from website_client.discovery import import_har
from website_client.discovery_manifest import merge_manifests, read_manifest, write_manifest
from website_client.discovery_manifest.records import Artifact, Confidence, Kind, Manifest, Protocol, Service, Source

GRAPHQL_ARCHIVE = FIXTURES / "manifest_recovery" / "graphql-query-without-response.har.json"
INVALID_REST_DEFINITION = FIXTURES / "manifest_recovery" / "rest-missing-path-parameter.json"
GRAPHQL_SCHEMA = FIXTURES / "schema.graphql"
INVALID_GRAPHQL_QUERY = FIXTURES / "manifest_recovery" / "graphql-unknown-query-field.graphql"
MIXED_BROWSER_ARCHIVE = FIXTURES / "manifest_recovery" / "rest-with-conflicting-graphql.har.json"


def test_generate_publishes_captured_rest_when_graphql_queries_conflict(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    archive_path: Path = MIXED_BROWSER_ARCHIVE,
) -> None:
    """Infer a REST client from one browser capture even when its GraphQL queries conflict.

    Args:
        tmp_path: Directory for discovery output and the generated package.
        capsys: Captures command status reports and diagnostics.
        archive_path: Synthetic browser archive containing a REST read and two versions of one GraphQL query.
    """
    discovery_path = tmp_path / "discovery"
    discovery_status = main(["discover", "--har", str(archive_path), "--output", str(discovery_path)])
    discovery_cli = capsys.readouterr()
    assert discovery_status == 0, f"Expected discovery to import the mixed capture. Diagnostics: {discovery_cli.err}"

    manifest_path = discovery_path / "manifest.json"
    manifest = read_manifest(manifest_path)
    services = {service.protocol: service for service in manifest.services}
    assert len(manifest.services) == 2 and set(services) == {Protocol.OPENAPI, Protocol.GRAPHQL}, services
    rest_service = services[Protocol.OPENAPI]
    graphql_service = services[Protocol.GRAPHQL]
    assert rest_service.confidence is Confidence.INFERRED, rest_service
    documents = {artifact.id: artifact for artifact in manifest.artifacts}
    rest_document = documents.get(rest_service.schema_artifact)
    assert rest_document is not None and rest_document.provenance.source is Source.INFERRED, "Expected an OpenAPI document inferred from the capture"
    captured_path = "/inventory/items"
    inferred_definition = json.loads(rest_document.content)
    inferred_read = inferred_definition["paths"][captured_path]["get"]
    assert len(graphql_service.operation_artifacts) == 2, "Expected both captured GraphQL definitions in the saved manifest"
    observed_queries = {strip_ignored_characters(documents[ref].content) for ref in graphql_service.operation_artifacts}
    expected_queries = {
        strip_ignored_characters("query ListItems { items { id } }"),
        strip_ignored_characters("query ListItems { items { state } }"),
    }
    assert observed_queries == expected_queries, f"Expected both versions of the captured query, got {observed_queries!r}"
    discovery_report = json.loads((discovery_path / "discovery.json").read_text(encoding="utf-8"))
    assert discovery_report["graphqlDefinitionConflicts"] == ["ListItems"], "Expected discovery to flag the two captured queries named ListItems"
    package_path = tmp_path / "client"

    exit_code = main(["generate", "--manifest", str(manifest_path), "--allow-inferred", "--output", str(package_path)])

    generation_cli = capsys.readouterr()
    assert exit_code == 0, f"Expected the inferred REST client to generate. Diagnostics: {generation_cli.err}"
    report = json.loads(generation_cli.out)
    saved_report = json.loads((package_path / "generation.json").read_text(encoding="utf-8"))
    assert saved_report == report, "Expected the saved generation report to match stdout"
    selected_service = report["lineage"]["service"]
    expected_endpoint = "https://inventory.example.test/"
    assert selected_service["id"] == rest_service.id and selected_service["protocol"] == "openapi", selected_service
    assert selected_service["endpoint"] == expected_endpoint, f"Expected the captured REST endpoint, got {selected_service!r}"
    observed_other_services = report["lineage"]["otherServices"]
    expected_other_services = [{"id": graphql_service.id, "status": "blocked"}]
    assert observed_other_services == expected_other_services, f"Expected only GraphQL to be blocked, got {observed_other_services!r}"

    definition = json.loads((package_path / "openapi.json").read_text(encoding="utf-8"))
    assert set(definition["paths"]) == {captured_path}, f"Expected only the captured REST path, got {definition['paths']!r}"
    captured_methods = definition["paths"][captured_path]
    assert set(captured_methods) == {"get"}, f"Expected only the captured GET, got {captured_methods!r}"
    rest_read = captured_methods["get"]
    operation_name = rest_read["operationId"]
    assert operation_name == inferred_read["operationId"], f"Expected generation to preserve the inferred REST operation, got {operation_name!r}"
    assert report["operations"] == [operation_name], f"Expected one generated REST operation, got {report['operations']!r}"
    operation_path = package_path / "service_client" / "api" / "default" / f"{operation_name}.py"
    assert operation_path.is_file(), f"Missing the generated REST operation at {operation_path}"


def test_generate_publishes_rest_when_graphql_is_blocked(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    blocked_graphql: Manifest,
) -> None:
    """A GraphQL query that fails schema validation leaves the published REST service usable.

    Args:
        tmp_path: Directory for the saved manifest and generated package.
        capsys: Captures the generation report and diagnostics.
        blocked_graphql: Manifest with a query that selects a field absent from its schema.
    """
    rest_manifest = Manifest.from_dict(openapi_bundle())
    rest_service = rest_manifest.services[0]
    graphql_service = blocked_graphql.services[0]
    manifest_path = tmp_path / "mixed-manifest.json"
    write_manifest(merge_manifests((blocked_graphql, rest_manifest)), manifest_path)
    package_path = tmp_path / "client"

    exit_code = main(["generate", "--manifest", str(manifest_path), "--output", str(package_path)])

    cli = capsys.readouterr()
    assert exit_code == 0, f"Expected REST generation to succeed. CLI diagnostics: {cli.err}"
    report = json.loads(cli.out)
    saved_report = json.loads((package_path / "generation.json").read_text(encoding="utf-8"))
    assert saved_report == report, "The saved generation report must match stdout"
    selected_service = report["lineage"]["service"]
    assert selected_service["id"] == rest_service.id, f"Expected REST service {rest_service.id}, got {selected_service!r}"
    assert selected_service["protocol"] == "openapi", f"Expected OpenAPI generation, got {selected_service!r}"
    assert selected_service["endpoint"] == rest_service.endpoint, f"Expected the published REST endpoint, got {selected_service!r}"
    expected_other_services = [{"id": graphql_service.id, "status": "blocked"}]
    observed_other_services = report["lineage"]["otherServices"]
    assert observed_other_services == expected_other_services, f"Expected GraphQL to be blocked, got {observed_other_services!r}"
    expected_operations = ["create_item", "get_item"]
    assert report["operations"] == expected_operations, f"Expected the REST operations {expected_operations!r}, got {report['operations']!r}"

    rest_definition = json.loads((package_path / "openapi.json").read_text(encoding="utf-8"))
    item_read = rest_definition["paths"]["/items/{item_id}"]["get"]
    assert item_read["operationId"] == "get_item", f"Expected a GET for one item in the published definition, got {item_read!r}"
    operation_directory = package_path / "service_client" / "api" / "default"
    for operation in expected_operations:
        operation_path = operation_directory / f"{operation}.py"
        assert operation_path.is_file(), f"Missing generated REST operation {operation} at {operation_path}"


def test_generate_publishes_captured_graphql_when_rest_is_blocked(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    blocked_rest: Manifest,
) -> None:
    """Publish one captured GraphQL read without a response sample or a usable REST definition.

    Args:
        tmp_path: Directory for the saved manifest and generated package.
        capsys: Capture the generation command's report and diagnostics.
        blocked_rest: Manifest containing one invalid inferred REST definition.
    """
    graphql_manifest = _capture_graphql_query()
    mixed_manifest = merge_manifests((blocked_rest, graphql_manifest))
    manifest_path = tmp_path / "mixed-manifest.json"
    write_manifest(mixed_manifest, manifest_path)
    package_path = tmp_path / "client"

    exit_code = main(["generate", "--manifest", str(manifest_path), "--output", str(package_path)])

    cli = capsys.readouterr()
    assert exit_code == 0, f"Expected GraphQL generation to succeed. CLI diagnostics: {cli.err}"
    report = json.loads(cli.out)
    persisted_report = json.loads((package_path / "generation.json").read_text(encoding="utf-8"))
    assert persisted_report == report, "The saved generation report must match the report on stdout"
    _assert_generated_graphql_report(report, blocked_rest.services[0])

    readme_path = package_path / "README.md"
    client_path = package_path / "service_client" / "client.py"
    operation_path = package_path / "operations" / "list_items.graphql"
    assert readme_path.is_file(), f"Missing generated README at {readme_path}"
    assert client_path.is_file(), f"Missing generated Python client at {client_path}"
    assert operation_path.is_file(), f"Missing captured GraphQL document at {operation_path}"
    expected_query = "query ListItems { items { state } }"
    observed_query = operation_path.read_text(encoding="utf-8")
    expected_document = strip_ignored_characters(expected_query)
    observed_document = strip_ignored_characters(observed_query)
    assert observed_document == expected_document, f"Expected the captured GraphQL query {expected_query!r}, got {observed_query!r}"


@pytest.mark.parametrize("protocol", [Protocol.OPENAPI, Protocol.GRAPHQL], ids=["rest", "graphql"])
def test_generate_with_only_a_blocked_service_reports_failure_without_package(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    blocked_rest: Manifest,
    blocked_graphql: Manifest,
    protocol: Protocol,
) -> None:
    """Refuse generation when the only service fails definition validation.

    Args:
        tmp_path: Directory for the saved manifest and requested package path.
        capsys: Capture CLI diagnostics and any stdout report.
        blocked_rest: Manifest containing one invalid inferred REST definition.
        blocked_graphql: Manifest with a query that selects a field absent from its schema.
        protocol: Protocol of the only available service.
    """
    manifest = blocked_rest if protocol is Protocol.OPENAPI else blocked_graphql
    manifest_path = tmp_path / "blocked-manifest.json"
    write_manifest(manifest, manifest_path)
    original_manifest = manifest_path.read_bytes()
    package_path = tmp_path / "client"
    expected_diagnostic = f"{manifest.services[0].id}:blocked"

    exit_code = main(["generate", "--manifest", str(manifest_path), "--output", str(package_path)])

    cli = capsys.readouterr()
    assert exit_code == 1, f"Expected generation to exit with status 1. CLI diagnostics: {cli.err}"
    assert expected_diagnostic in cli.err, f"Expected {expected_diagnostic!r} in CLI diagnostics, got {cli.err!r}"
    assert cli.out == "", f"Unexpected generation report on stdout: {cli.out!r}"
    assert not package_path.exists(), f"Unexpected package at {package_path}"
    assert manifest_path.read_bytes() == original_manifest, f"Generation changed the saved manifest at {manifest_path}"


def _capture_graphql_query(*, archive_path: Path = GRAPHQL_ARCHIVE) -> Manifest:
    """Import a recorded query and preserve its document and endpoint as discovery evidence.

    Args:
        archive_path: Synthetic HTTP archive with a named GraphQL query and no response.

    Returns:
        The discovery manifest from the imported request.
    """
    discovery = import_har(archive_path)
    return capture_manifest(discovery, discovery.files("har"))


def _assert_generated_graphql_report(report: dict[str, object], rest_service: Service) -> None:
    """Check the published operation and the reason the package covers only GraphQL.

    Args:
        report: JSON report printed after successful generation.
        rest_service: Service with the invalid inferred REST definition.
    """
    expected_endpoint = "https://api.example.test/graphql"
    expected_operations = ["ListItems"]
    expected_other_services = [{"id": rest_service.id, "status": "blocked"}]

    lineage = report.get("lineage")
    assert isinstance(lineage, dict), f"Missing generation lineage in {report!r}"
    selected_service = lineage.get("service")
    assert isinstance(selected_service, dict), f"Missing selected service in {lineage!r}"
    observed_endpoint = selected_service.get("endpoint")
    observed_operations = report.get("operations")
    observed_other_services = lineage.get("otherServices")
    assert observed_endpoint == expected_endpoint, "Generation must report the captured GraphQL endpoint"
    assert observed_operations == expected_operations, "Generation must report only the captured GraphQL read"
    assert observed_other_services == expected_other_services, "Generation must report the REST service as blocked"
    assert report.get("schemaValidated") is False, "A captured query alone does not establish schema validation"
    assert report.get("liveVerified") is False, "Offline generation must report that the service has not been verified live"


@pytest.fixture
def blocked_rest(*, definition_path: Path = INVALID_REST_DEFINITION) -> Manifest:
    """Create the manifest used to test an inferred REST definition with a missing parameter.

    Args:
        definition_path: OpenAPI fixture missing the declaration for `item_id`.

    Returns:
        A discovery manifest with one REST service and its inferred definition.
    """
    definition_text = definition_path.read_text(encoding="utf-8")
    definition = Artifact.create(definition_path.name, Kind.OPENAPI, definition_text, Source.INFERRED)
    service = Service.create(
        Protocol.OPENAPI,
        "https://inventory.example.test",
        definition.id,
        confidence=Confidence.INFERRED,
    )
    return Manifest.create((definition,), (service,))


@pytest.fixture
def blocked_graphql(*, schema_path: Path = GRAPHQL_SCHEMA, query_path: Path = INVALID_GRAPHQL_QUERY) -> Manifest:
    """Build a GraphQL manifest whose operation fails validation against its schema.

    Args:
        schema_path: Existing inventory schema that defines item and createItem.
        query_path: Query fixture that selects the undefined missingCollection field.

    Returns:
        A discovery manifest with one GraphQL service that refers to the schema and query documents by ID.
    """
    schema = Artifact.create(schema_path.name, Kind.GRAPHQL_SCHEMA, schema_path.read_text(encoding="utf-8"), Source.EXTERNAL)
    query = Artifact.create(query_path.name, Kind.GRAPHQL_OPERATIONS, query_path.read_text(encoding="utf-8"), Source.EXTERNAL)
    service = Service.create(Protocol.GRAPHQL, "https://api.example.test/graphql", schema.id, (query.id,))
    return Manifest.create((schema, query), (service,))
