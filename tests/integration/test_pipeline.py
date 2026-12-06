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

from tests.support.api_bundles import FIXTURES, graphql_bundle, openapi_bundle
from website_client import pipeline
from website_client.browser import BrowserError
from website_client.bundle_capture import capture_bundle
from website_client.discovery import Discovery
from website_client.discovery_manifest import digest, encoded, sha256, write_bundle
from website_client.normalization import normalize_bundle
from website_client.pipeline import generate_bundle

# Allow installed generators to start, but fail a stalled subprocess or pipe.
PIPELINE_TIMEOUT_SECONDS = 40
# A producer error distinguishable from the CLI's ordinary failure status of 1.
PRODUCER_FAILURE_EXIT_CODE = 7


def command(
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
    """
    return subprocess.run(
        [sys.executable, "-m", "website_client.cli", *arguments],
        input=stdin,
        text=True,
        capture_output=True,
        cwd=working_directory,
        timeout=timeout_seconds,
    )


def test_cli_import_and_normalize_accept_standard_input_and_merge() -> None:
    """Piped OpenAPI input retains its producer and normalizes to a ready service with diagnostics on stderr."""
    imported = command(
        [
            "import",
            "--openapi",
            "-",
            "--endpoint",
            "https://example.test",
            "--producer",
            "upstream-tool",
        ],
        (FIXTURES / "openapi.json").read_text(),
    )
    assert imported.returncode == 0, imported.stderr
    source_bundle = json.loads(imported.stdout)
    assert source_bundle["producer"]["name"] == "upstream-tool"

    normalized = command(["normalize", "--input", "-"], imported.stdout)
    assert normalized.returncode == 0, normalized.stderr
    assert json.loads(normalized.stdout)["services"][0]["status"] == "ready"
    assert "Normalized services" in normalized.stderr
    assert "Normalized services" not in normalized.stdout


def test_generate_from_manifest_preserves_an_api_with_zero_endpoints(tmp_path: Path) -> None:
    """An empty OpenAPI manifest produces a package with login support and no operations.

    Args:
        tmp_path: Directory for the source manifest and generated package.
    """
    manifest = tmp_path / "manifest.json"
    write_bundle(openapi_bundle(paths={}), manifest)
    output = tmp_path / "empty-client"

    report = generate_bundle(manifest, output, "empty-client")

    assert report["generator"] == "openapi-python-client"
    assert report["operations"] == []
    assert (output / "empty_client/client.py").is_file()
    assert (output / "empty_client/_login.py").is_file()


def test_generation_from_only_a_manifest_is_offline_and_records_hashes(tmp_path: Path) -> None:
    """A saved GraphQL manifest produces operations and hashes without a capture directory.

    Args:
        tmp_path: Directory for the source manifest and generated package.
    """
    source_bundle = graphql_bundle()
    manifest = tmp_path / "manifest.json"
    write_bundle(source_bundle, manifest)
    output = tmp_path / "client"

    report = generate_bundle(manifest, output, "bundle-client")

    delivered_operations = (output / "operations.graphql").read_text()
    assert report["operations"] == ["CreateItem", "GetItem"]
    assert report["lineage"]["inputBundleSha256"] == digest(source_bundle)
    assert report["operationsSha256"] == sha256(delivered_operations)
    assert report["lineage"]["sourceSchemaArtifact"]["sha256"] == source_bundle["artifacts"][0]["sha256"]
    assert not (output / "exploration.json").exists()


def test_generate_cli_reads_normalized_bundle_from_stdin(tmp_path: Path) -> None:
    """The generate command accepts a normalized bundle on stdin and publishes both REST operations.

    Args:
        tmp_path: Directory for the generated package.
    """
    normalized_manifest = encoded(normalize_bundle(openapi_bundle()))
    output = tmp_path / "client"

    result = command(
        [
            "generate",
            "--bundle",
            "-",
            "--name",
            "pipe-client",
            "--output",
            str(output),
        ],
        normalized_manifest,
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["operations"] == ["create_item", "get_item"]
    assert (output / "generation.json").exists()


def test_tampered_bundle_does_not_publish_a_client(tmp_path: Path) -> None:
    """Content that no longer matches its hash prevents generation.

    Args:
        tmp_path: Parent of the output directory, which must stay absent.
    """
    bundle = openapi_bundle()
    bundle["artifacts"][0]["content"] += "tampered"
    output = tmp_path / "client"

    result = command(
        ["generate", "--bundle", "-", "--output", str(output)],
        encoded(bundle),
    )
    assert result.returncode != 0, "Generation accepted a manifest with a mismatched content hash."
    assert not output.exists()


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
    truncated_payload = encoded(openapi_bundle())[:-20]

    result = run_producer_pipeline(tmp_path, truncated_payload, producer_exit_code)

    assert result.returncode != 0, "The pipeline accepted incomplete JSON."
    assert result.stdout == ""
    assert not (tmp_path / "client").exists()


def test_pipefail_reports_late_producer_failure_but_cannot_undo_generation(tmp_path: Path, *, producer_exit_code: int = PRODUCER_FAILURE_EXIT_CODE) -> None:
    """The pipeline reports producer failure even after generation writes the package.

    Args:
        tmp_path: Directory for the valid manifest and generated package.
        producer_exit_code: Nonzero status returned after the producer writes valid JSON.
    """
    payload = encoded(openapi_bundle())

    result = run_producer_pipeline(tmp_path, payload, producer_exit_code)

    assert result.returncode == producer_exit_code, result.stderr
    assert (tmp_path / "client/generation.json").exists()


def test_normalize_success_reports_blocked_apis_without_claiming_generation(tmp_path: Path) -> None:
    """Missing GraphQL definitions yield a blocked service without generating a client.

    Args:
        tmp_path: Empty directory used as the command's working directory.
    """
    manifest = encoded(graphql_bundle(schema=False, operations=False))

    result = command(["normalize"], manifest, working_directory=tmp_path)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["services"][0]["status"] == "blocked"
    assert not (tmp_path / "client").exists()


def test_cli_combines_piped_operations_with_a_file_schema(tmp_path: Path) -> None:
    """Normalization merges piped operations with a saved schema into a ready GraphQL service.

    Args:
        tmp_path: Directory for the manifest containing only the schema.
    """
    source = tmp_path / "registry.json"
    write_bundle(graphql_bundle(operations=False), source)

    result = command(
        ["normalize", "--input", "-", "--input", str(source)],
        encoded(graphql_bundle(schema=False)),
    )

    assert result.returncode == 0, result.stderr
    service = json.loads(result.stdout)["services"][0]
    assert service["status"] == "ready"
    assert service["operationNames"] == ["CreateItem", "GetItem"]


def test_merge_input_budget_stops_reading_before_all_inputs_accumulate(tmp_path: Path) -> None:
    """Two individually valid manifests exceeding the shared byte limit produce no merged output.

    Args:
        tmp_path: Directory for both inputs and the prospective merged manifest.
    """
    content = encoded(graphql_bundle())
    first_bundle_path, second_bundle_path = tmp_path / "first.json", tmp_path / "second.json"
    first_bundle_path.write_text(content)
    second_bundle_path.write_text(content)
    # One bundle fits; two must exceed the aggregate input limit.
    single_bundle_with_headroom_bytes = len(content.encode()) + 10
    output = tmp_path / "merged.json"
    options = argparse.Namespace(
        command="normalize",
        input=[str(first_bundle_path), str(second_bundle_path)],
        output=str(output),
        bind_schema=[],
        bind_operations=[],
    )

    with pytest.raises(BrowserError, match="size limit"):
        pipeline.run_offline(options, max_bundle_bytes=single_bundle_with_headroom_bytes)

    assert not output.exists()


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
    bundle = capture_bundle(discovery, files)
    assert {item["name"] for item in bundle["artifacts"]} == set(files)
    assert any(item["kind"] == "graphql-schema" for item in bundle["artifacts"])
    service = bundle["services"][0]
    assert normalize_bundle(bundle)["services"][0]["status"] == "blocked"
    normalized = normalize_bundle(bundle, bind_operations=[service["id"] + "=operations-0001.graphql"])
    assert normalized["services"][0]["status"] == "ready"


def test_browser_sign_in_is_tied_to_an_observed_operation() -> None:
    """A same-origin health request does not associate an unrelated API with a browser session."""
    from website_client.bundle_capture import capture_manifest, captured_website
    from website_client.discovery_manifest.records import Protocol, Service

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
    assert captured_website(manifest, service, openapi_paths={"/record": {"get": {}}}) is None
    assert captured_website(manifest, service, openapi_paths={"/status.json": {"get": {}}}) == website
