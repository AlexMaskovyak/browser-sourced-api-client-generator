"""Verify what the CLI can publish from a mixed, incomplete capture."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from tests.support.api_bundles import FIXTURES
from website_client.cli import main
from website_client.discovery_manifest import read_manifest, write_manifest
from website_client.discovery_manifest.records import Artifact, Manifest, Protocol, Service, Source

MIXED_CAPTURE = FIXTURES / "manifest_recovery" / "mixed.har.json"
API_ENDPOINT = "https://api.example.test/graphql"
REST_ROUTE = "/api/items/{id_3}"


@pytest.fixture
def capture_with_blocked_rest(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    archive: Path = MIXED_CAPTURE,
    rest_route: str = REST_ROUTE,
) -> tuple[Manifest, Service]:
    """Import a synthetic archive and return its manifest with an invalid REST definition.

    Args:
        tmp_path: Temporary directory for the saved discovery output.
        capsys: Capture the CLI's JSON result and error output.
        archive: Synthetic archive with a REST read and a GraphQL read.
        rest_route: Inferred REST route whose required path parameter is removed.

    Returns:
        The modified manifest and the REST service that references the invalid definition.
    """
    discovery_output = tmp_path / "discovery"

    exit_code = main(["discover", "--har", str(archive), "--output", str(discovery_output)])

    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    discovery_report = json.loads((discovery_output / "discovery.json").read_text())
    assert discovery_report["completeServiceCoverage"] is False, discovery_report
    assert json.loads(captured.out)["clientGenerated"] is False, captured.out

    manifest = read_manifest(discovery_output / "manifest.json")
    rest_service = next(service for service in manifest.services if service.protocol is Protocol.OPENAPI)
    source = next(item for item in manifest.artifacts if item.id == rest_service.schema_artifact)
    definition = json.loads(source.content)
    rest_read = definition["paths"][rest_route]["get"]
    observed_parameters = [(item["name"], item["in"], item["required"]) for item in rest_read["parameters"]]
    expected_parameters = [("id_3", "path", True)]
    assert observed_parameters == expected_parameters

    # Recreate the missing placeholder declaration in a saved inference result.
    rest_read["parameters"] = []
    invalid_definition = Artifact.create(source.name, source.kind, json.dumps(definition), Source.INFERRED)
    blocked_rest = replace(rest_service, schema_artifact=invalid_definition.id)
    artifacts = tuple(invalid_definition if item == source else item for item in manifest.artifacts)
    services = tuple(blocked_rest if service == rest_service else service for service in manifest.services)
    return replace(manifest, artifacts=artifacts, services=services), blocked_rest


def test_generate_keeps_captured_graphql_when_rest_definition_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    capture_with_blocked_rest: tuple[Manifest, Service],
    *,
    api_endpoint: str = API_ENDPOINT,
) -> None:
    """A blocked REST contract leaves the captured GraphQL query available on its own host.

    Args:
        tmp_path: Temporary directory for the saved manifest and generated package.
        capsys: Capture generation's JSON report or error.
        capture_with_blocked_rest: Mixed manifest and the REST service with invalid OpenAPI.
        api_endpoint: Recorded HTTPS endpoint of the GraphQL service.
    """
    manifest, blocked_rest = capture_with_blocked_rest
    manifest_path = tmp_path / "mixed-manifest.json"
    write_manifest(manifest, manifest_path)
    output = tmp_path / "client"

    exit_code = main(["generate", "--manifest", str(manifest_path), "--output", str(output)])

    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    report = json.loads(captured.out)
    assert report["lineage"]["service"]["endpoint"] == api_endpoint, report["lineage"]
    assert report["operations"] == ["ListItems"], report
    assert report["schemaValidated"] is False, report
    assert report["liveVerified"] is False, report
    expected_exclusions = [{"id": blocked_rest.id, "status": "blocked"}]
    assert report["lineage"]["otherServices"] == expected_exclusions, report["lineage"]
    saved_report = json.loads((output / "generation.json").read_text())
    assert saved_report == report, saved_report
    assert (output / "README.md").is_file()
    assert (output / "service_client/client.py").is_file()


def test_generate_with_only_blocked_rest_leaves_no_package(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    capture_with_blocked_rest: tuple[Manifest, Service],
) -> None:
    """A manifest with only a blocked service fails and leaves its evidence available.

    Args:
        tmp_path: Temporary directory for the input manifest and requested package.
        capsys: Capture the CLI diagnostics and check that no success report appears.
        capture_with_blocked_rest: Mixed manifest from which to keep only the blocked REST service.
    """
    manifest, blocked_rest = capture_with_blocked_rest
    manifest_path = tmp_path / "blocked-manifest.json"
    write_manifest(replace(manifest, services=(blocked_rest,)), manifest_path)
    saved_manifest = manifest_path.read_bytes()
    output = tmp_path / "client"

    exit_code = main(["generate", "--manifest", str(manifest_path), "--output", str(output)])

    captured = capsys.readouterr()
    assert exit_code == 1, captured
    assert f"{blocked_rest.id}:blocked" in captured.err, captured.err
    assert captured.out == "", captured.out
    assert not output.exists(), f"Unexpected package directory at {output}"
    assert manifest_path.read_bytes() == saved_manifest, "Generation changed the saved evidence"
