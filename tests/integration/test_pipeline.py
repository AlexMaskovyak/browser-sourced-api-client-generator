"""Exercise command boundaries from saved manifests to generated packages."""

import argparse
import json
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from graphql import build_schema, get_introspection_query, graphql_sync

from tests.support.api_manifests import FIXTURES, graphql_manifest, openapi_manifest
from website_client import pipeline
from website_client.browser import BrowserError
from website_client.discovery import Discovery
from website_client.discovery_manifest import digest, encoded, sha256, write_manifest
from website_client.discovery_manifest.records import Kind, Status
from website_client.manifest_capture import capture_manifest
from website_client.normalization import normalize_manifest
from website_client.pipeline import generate_from_manifest

# Allow installed generators to start, but fail a stalled subprocess or pipe.
PIPELINE_TIMEOUT_SECONDS = 40
# A producer error distinguishable from the CLI's ordinary failure status of 1.
PRODUCER_FAILURE_EXIT_CODE = 7


def run_generator_cli(
    arguments: Sequence[str],
    stdin: str | None = None,
    *,
    working_directory: Path | None = None,
    timeout_seconds: int = PIPELINE_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run the generator CLI and capture its text output and exit status.

    Args:
        arguments: CLI arguments starting with the subcommand.
        stdin: Text to pipe to the command, when needed.
        working_directory: Directory in which to start the process. Omit to inherit it.
        timeout_seconds: Maximum subprocess run time in seconds.

    Returns:
        The completed process. Tests read returncode for the exit status,
        stdout for the JSON result, and stderr for progress or diagnostics.
    """
    return subprocess.run(
        [sys.executable, "-m", "website_client.cli", *arguments],
        input=stdin,
        text=True,
        capture_output=True,
        cwd=working_directory,
        timeout=timeout_seconds,
    )


def test_import_and_normalize_keep_json_on_stdout_and_progress_on_stderr(*, fixtures: Path = FIXTURES) -> None:
    """Require the piped import to produce a ready API and keep diagnostics out of JSON.

    Args:
        fixtures: Directory containing the sample OpenAPI definition.
    """
    openapi_source = (fixtures / "openapi.json").read_text()

    import_process = run_generator_cli(
        [
            "import",
            "--openapi",
            "-",
            "--endpoint",
            "https://example.test",
            "--producer",
            "upstream-tool",
        ],
        openapi_source,
    )
    assert import_process.returncode == 0, import_process.stderr
    imported_manifest = json.loads(import_process.stdout)
    assert imported_manifest["producer"]["name"] == "upstream-tool"

    normalize_process = run_generator_cli(["normalize", "--input", "-"], import_process.stdout)

    assert normalize_process.returncode == 0, normalize_process.stderr
    normalized_manifest = json.loads(normalize_process.stdout)
    assert normalized_manifest["services"][0]["status"] == "ready"
    assert "Normalized services" in normalize_process.stderr


def test_generate_from_manifest_preserves_an_api_with_zero_endpoints(tmp_path: Path) -> None:
    """An empty OpenAPI manifest produces a package with login support and no operations.

    Args:
        tmp_path: Directory for the source manifest and generated package.
    """
    manifest = tmp_path / "manifest.json"
    write_manifest(openapi_manifest(paths={}), manifest)
    output = tmp_path / "empty-client"

    report = generate_from_manifest(manifest, output, "empty-client")

    assert report["generator"] == "openapi-python-client", "The empty OpenAPI definition must still use the OpenAPI generator."
    assert report["operations"] == [], "The generator must produce zero operations from a definition with no endpoints."
    assert (output / "empty_client/client.py").is_file(), "The empty definition must still produce the client module."
    assert (output / "empty_client/_login.py").is_file(), "The empty definition must retain the generated login module."


def test_generation_from_only_a_manifest_is_offline_and_records_hashes(tmp_path: Path) -> None:
    """A saved GraphQL manifest produces operations and hashes without a capture directory.

    Args:
        tmp_path: Directory for the source manifest and generated package.
    """
    source_manifest = graphql_manifest()
    manifest = tmp_path / "manifest.json"
    write_manifest(source_manifest, manifest)
    output = tmp_path / "client"

    report = generate_from_manifest(manifest, output, "manifest-client")

    generation_report = json.loads((output / "generation.json").read_text())
    delivered_operations = (output / "operations.graphql").read_text()
    source_schema_id = source_manifest.services[0].schema_artifact
    source_schema = next(item for item in source_manifest.artifacts if item.id == source_schema_id)
    assert generation_report == report, "The generation report returned to Python must match generation.json on disk."
    assert report["operations"] == ["CreateItem", "GetItem"], "The saved GraphQL manifest must generate CreateItem and GetItem in order."
    assert report["lineage"]["inputManifestSha256"] == digest(source_manifest.to_dict()), "The generation report must hash the canonical input manifest."
    assert report["operationsSha256"] == sha256(delivered_operations), "The recorded operations digest must match the delivered GraphQL operation text."
    assert (
        report["lineage"]["sourceSchemaArtifact"]["id"] == source_schema_id
    ), "The generation report must identify the source schema referenced by the selected service."
    assert report["lineage"]["sourceSchemaArtifact"]["sha256"] == source_schema.sha256, "The report must carry the original schema document digest."
    assert not (output / "exploration.json").exists(), "Offline generation from a manifest must not publish an exploration report."


def test_generate_cli_reads_normalized_manifest_from_stdin(tmp_path: Path) -> None:
    """The generate command accepts a normalized manifest on stdin and publishes both REST operations.

    Args:
        tmp_path: Directory for the generated package.
    """
    normalized_manifest = encoded(normalize_manifest(openapi_manifest()).to_dict())
    output = tmp_path / "client"

    generate_process = run_generator_cli(
        [
            "generate",
            "--manifest",
            "-",
            "--name",
            "pipe-client",
            "--output",
            str(output),
        ],
        normalized_manifest,
    )

    assert generate_process.returncode == 0, f"The CLI must generate from the normalized manifest on stdin: {generate_process.stderr}"
    report = json.loads(generate_process.stdout)
    assert report["operations"] == ["create_item", "get_item"], "Generation from stdin must include both expected REST operations."
    assert (output / "generation.json").exists(), "The CLI must write generation.json for the project generated from stdin."


def test_tampered_manifest_does_not_publish_a_client(tmp_path: Path) -> None:
    """Content that no longer matches its hash prevents generation.

    Args:
        tmp_path: Parent of the output directory, which must stay absent.
    """
    manifest_json = openapi_manifest().to_dict()
    manifest_json["artifacts"][0]["content"] += "tampered"
    output = tmp_path / "client"

    generate_process = run_generator_cli(
        ["generate", "--manifest", "-", "--output", str(output)],
        encoded(manifest_json),
    )
    assert generate_process.returncode != 0, "Generation accepted a manifest with a mismatched content hash."
    assert not output.exists(), "Generation must leave the output directory absent after detecting tampered content."


def run_producer_pipeline(
    tmp_path: Path,
    payload: str,
    exit_code: int,
    *,
    fixtures: Path = FIXTURES,
    timeout_seconds: int = PIPELINE_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run the producer, normalize and generate steps in Bash with pipefail enabled.

    Args:
        tmp_path: Directory for the producer's input and generated package.
        payload: Text for the synthetic producer to emit.
        exit_code: Process exit status for the producer after it emits the payload.
        fixtures: Directory that supplies the producer script.
        timeout_seconds: Maximum time for the full pipeline to finish.

    Returns:
        The Bash process result. With pipefail enabled a failing command
        determines the exit status. Stdout contains the final generation report
        when generation succeeds, and stderr carries the commands' diagnostics.
    """
    payload_path = tmp_path / "producer-output.json"
    payload_path.write_text(payload)
    commands = [
        [
            sys.executable,
            str(fixtures / "pipeline_producer.py"),
            str(payload_path),
            str(exit_code),
        ],
        [sys.executable, "-m", "website_client.cli", "normalize", "--input", "-"],
        [
            sys.executable,
            "-m",
            "website_client.cli",
            "generate",
            "--manifest",
            "-",
            "--output",
            str(tmp_path / "client"),
        ],
    ]
    return subprocess.run(
        [
            "/bin/bash",
            "-o",
            "pipefail",
            "-c",
            " | ".join(shlex.join(arguments) for arguments in commands),
        ],
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )


def test_truncated_producer_output_stops_generation(tmp_path: Path, *, producer_exit_code: int = PRODUCER_FAILURE_EXIT_CODE) -> None:
    """An interrupted producer leaves no report or package.

    Args:
        tmp_path: Directory for the incomplete manifest and prospective package.
        producer_exit_code: Nonzero status returned by the interrupted producer.
    """
    # Drop the closing JSON structure to simulate a producer interrupted mid-write.
    truncated_payload = encoded(openapi_manifest().to_dict())[:-20]

    result = run_producer_pipeline(tmp_path, truncated_payload, producer_exit_code)

    assert result.returncode != 0, "The pipeline accepted incomplete JSON."
    assert result.stdout == "", "The command pipeline must emit no report when the manifest JSON is truncated."
    assert not (tmp_path / "client").exists(), "Truncated input must leave the client output directory absent."


def test_pipefail_reports_late_producer_failure_but_cannot_undo_generation(tmp_path: Path, *, producer_exit_code: int = PRODUCER_FAILURE_EXIT_CODE) -> None:
    """The pipeline reports producer failure even after generation writes the package.

    Args:
        tmp_path: Directory for the valid manifest and generated package.
        producer_exit_code: Nonzero status returned after the producer writes valid JSON.
    """
    payload = encoded(openapi_manifest().to_dict())

    result = run_producer_pipeline(tmp_path, payload, producer_exit_code)

    assert result.returncode == producer_exit_code, f"Expected the producer's late exit status {producer_exit_code}, got {result.returncode}: {result.stderr}"
    assert (
        tmp_path / "client/generation.json"
    ).exists(), "The already published client must keep its report when the producer fails after emitting valid JSON."


def test_normalize_success_reports_blocked_apis_without_claiming_generation(tmp_path: Path) -> None:
    """Missing GraphQL definitions yield a blocked service without generating a client.

    Args:
        tmp_path: Empty directory used as the command's working directory.
    """
    manifest = encoded(graphql_manifest(schema=False, operations=False).to_dict())

    normalize_process = run_generator_cli(["normalize"], manifest, working_directory=tmp_path)

    assert normalize_process.returncode == 0, f"Normalization must succeed even when the service is blocked: {normalize_process.stderr}"
    assert (
        json.loads(normalize_process.stdout)["services"][0]["status"] == "blocked"
    ), "Normalization must report a blocked service when no GraphQL definition or operations are supplied."
    assert list(tmp_path.iterdir()) == [], "Normalizing to stdout must leave the working directory empty."


def test_cli_combines_piped_operations_with_a_file_schema(tmp_path: Path) -> None:
    """Normalization merges piped operations with a saved schema into a ready GraphQL service.

    Args:
        tmp_path: Directory for the manifest containing only the schema.
    """
    source = tmp_path / "registry.json"
    write_manifest(graphql_manifest(operations=False), source)

    normalize_process = run_generator_cli(
        ["normalize", "--input", "-", "--input", str(source)],
        encoded(graphql_manifest(schema=False).to_dict()),
    )

    assert normalize_process.returncode == 0, f"Normalization must combine the operations and saved schema: {normalize_process.stderr}"
    service = json.loads(normalize_process.stdout)["services"][0]
    assert service["status"] == "ready", "The file schema and matching operations from stdin must produce a ready service."
    assert service["operationNames"] == ["CreateItem", "GetItem"], "The merged service must retain both CreateItem and GetItem in order."


def test_normalize_charges_canonical_bytes_before_opening_the_next_manifest(tmp_path: Path) -> None:
    """Reject the second input when canonical JSON uses more bytes than the files on disk.

    Args:
        tmp_path: Directory for both inputs and the prospective merged manifest.
    """
    manifest_json = graphql_manifest().to_dict()
    compact_json = json.dumps(manifest_json, separators=(",", ":")).encode("utf-8")
    canonical_size_bytes = len(encoded(manifest_json).encode("utf-8"))
    first_manifest_path, second_manifest_path = tmp_path / "first.json", tmp_path / "second.json"
    first_manifest_path.write_bytes(compact_json)
    second_manifest_path.write_bytes(compact_json)
    # Both files would fit if normalization charged only the compact bytes on disk.
    shared_byte_limit = canonical_size_bytes + len(compact_json) - 1
    assert len(compact_json) * 2 <= shared_byte_limit, "The compact fixtures must fit before canonical formatting."
    output = tmp_path / "merged.json"
    options = argparse.Namespace(
        command="normalize",
        input=[str(first_manifest_path), str(second_manifest_path)],
        output=str(output),
        bind_schema=[],
        bind_operations=[],
    )

    with pytest.raises(BrowserError, match="size limit"):
        pipeline.run_offline(options, max_manifest_bytes=shared_byte_limit)

    assert not output.exists(), "An input that exceeds the combined byte limit must leave the output file absent."


def test_discovery_manifest_preserves_schemas_and_frontend_documents_beyond_har() -> None:
    """Captured schema and frontend operations survive export and become ready after explicit association."""
    discovery = Discovery()
    endpoint = "https://example.test/graphql"
    query = get_introspection_query()
    introspection_response = graphql_sync(build_schema((FIXTURES / "schema.graphql").read_text()), query).formatted
    discovery.add(
        {
            "request": {
                "url": endpoint,
                "method": "POST",
                "postData": {"text": json.dumps({"query": query, "operationName": "IntrospectionQuery"})},
            },
            "response": {
                "status": 200,
                "content": {"mimeType": "application/json", "text": json.dumps(introspection_response)},
            },
        }
    )
    operations_text = (FIXTURES / "operations.graphql").read_text()
    discovery.documents[sha256(operations_text)] = operations_text
    discovery.document_declarations[sha256(operations_text)] = {"https://example.test/app.js"}
    files = discovery.files("browser")
    manifest = capture_manifest(discovery, files)
    assert {item.name for item in manifest.artifacts} == set(files), "Every exported capture file must appear in the manifest."
    assert any(item.kind is Kind.GRAPHQL_SCHEMA for item in manifest.artifacts), "The GraphQL schema must survive capture."
    service = manifest.services[0]
    unassigned = normalize_manifest(manifest)
    assert unassigned.services[0].status is Status.BLOCKED, "An unassigned operation must leave the service blocked."
    normalized = normalize_manifest(manifest, bind_operations=[service.id + "=operations-0001.graphql"])
    assert normalized.services[0].status is Status.READY, "Assigning the operation must make the service ready."


def test_browser_sign_in_is_tied_to_an_observed_operation() -> None:
    """A same-origin health request does not associate an unrelated API with a browser session."""
    from website_client.discovery_manifest.records import Protocol, Service
    from website_client.manifest_capture import capture_manifest, captured_website

    website = "https://portal.example.test/dashboard"
    service = Service.create(Protocol.OPENAPI, "https://api.example.test")
    discovery = Discovery()
    discovery.add(
        {
            "request": {"url": "https://api.example.test/status.json", "method": "GET"},
            "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"status":"ok"}'}},
        }
    )
    manifest = capture_manifest(discovery, discovery.files("browser", sign_in_url=website))
    assert (
        captured_website(manifest, service, openapi_paths={"/record": {"get": {}}}) is None
    ), "An unrelated route must not attach the captured site to the selected service."
    assert (
        captured_website(manifest, service, openapi_paths={"/status.json": {"get": {}}}) == website
    ), "The observed status operation must associate its recorded sign-in site."
