"""Exercise command boundaries from saved manifests to generated packages."""

import json
import subprocess
import sys

import pytest
from graphql import build_schema, get_introspection_query, graphql_sync

from tests.support.api_bundles import FIXTURES, graphql_bundle, openapi_bundle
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


def command(arguments, stdin=None):
    """Run the generator CLI with optional piped input and capture its output and exit status."""
    return subprocess.run(
        [sys.executable, "-m", "website_client.cli", *arguments],
        input=stdin,
        text=True,
        capture_output=True,
        timeout=PIPELINE_TIMEOUT_SECONDS,
    )


def test_cli_import_and_normalize_accept_standard_input_and_merge(tmp_path):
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


def test_generate_from_manifest_preserves_an_api_with_zero_endpoints(tmp_path):
    """An empty OpenAPI manifest produces a package with login support and no operations."""
    manifest = tmp_path / "manifest.json"
    write_bundle(openapi_bundle(paths={}), manifest)
    output = tmp_path / "empty-client"

    report = generate_bundle(manifest, output, "empty-client")

    assert report["generator"] == "openapi-python-client"
    assert report["operations"] == []
    assert (output / "empty_client/client.py").is_file()
    assert (output / "empty_client/_login.py").is_file()


def test_generation_from_only_a_manifest_is_offline_and_records_hashes(tmp_path):
    """A saved GraphQL manifest produces operations and source hashes without browser exploration output."""
    source_bundle = graphql_bundle()
    manifest = tmp_path / "manifest.json"
    write_bundle(source_bundle, manifest)
    report = generate_bundle(manifest, tmp_path / "client", "bundle-client")
    assert report["operations"] == ["CreateItem", "GetItem"]
    assert report["lineage"]["inputBundleSha256"] == digest(source_bundle)
    assert report["operationsSha256"] == sha256((tmp_path / "client/operations.graphql").read_text())
    assert report["lineage"]["sourceSchemaArtifact"]["sha256"] == source_bundle["artifacts"][0]["sha256"]
    assert not (tmp_path / "client/exploration.json").exists()


def test_generate_cli_reads_normalized_bundle_from_stdin(tmp_path):
    """The generate command accepts a normalized bundle on stdin and publishes both REST operations."""
    result = command(
        [
            "generate",
            "--bundle",
            "-",
            "--name",
            "pipe-client",
            "--output",
            str(tmp_path / "client"),
        ],
        encoded(normalize_bundle(openapi_bundle())),
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["operations"] == ["create_item", "get_item"]
    assert (tmp_path / "client/generation.json").exists()


def test_tampered_bundle_does_not_publish_a_client(tmp_path):
    """A bundle whose content no longer matches its hash fails without publishing a client directory."""
    bundle = openapi_bundle()
    bundle["artifacts"][0]["content"] += "tampered"
    result = command(
        ["generate", "--bundle", "-", "--output", str(tmp_path / "client")],
        encoded(bundle),
    )
    assert result.returncode != 0
    assert not (tmp_path / "client").exists()


def run_producer_pipeline(tmp_path, payload, exit_code):
    """Pipe a producer through normalization and generation while preserving upstream exit failures."""
    import shlex

    payload_path = tmp_path / "producer-output.json"
    payload_path.write_text(payload)
    commands = [
        [
            sys.executable,
            str(FIXTURES / "pipeline_producer.py"),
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
        timeout=PIPELINE_TIMEOUT_SECONDS,
    )


def test_truncated_producer_output_stops_generation(tmp_path):
    # Drop the closing JSON structure to simulate a producer interrupted mid-write.
    """An interrupted JSON producer makes the pipeline fail without output or a generated client."""
    truncated_payload = encoded(openapi_bundle())[:-20]
    result = run_producer_pipeline(tmp_path, truncated_payload, PRODUCER_FAILURE_EXIT_CODE)
    assert result.returncode != 0
    assert result.stdout == ""
    assert not (tmp_path / "client").exists()


def test_pipefail_reports_late_producer_failure_but_cannot_undo_generation(tmp_path):
    """A producer failure after valid output remains visible even when downstream generation completes."""
    result = run_producer_pipeline(tmp_path, encoded(openapi_bundle()), PRODUCER_FAILURE_EXIT_CODE)
    assert result.returncode == PRODUCER_FAILURE_EXIT_CODE
    assert (tmp_path / "client/generation.json").exists()


def test_normalize_success_reports_blocked_apis_without_claiming_generation(tmp_path):
    """Missing GraphQL schema and operations yield a blocked service without generating a client."""
    result = command(["normalize"], encoded(graphql_bundle(schema=False, operations=False)))
    assert result.returncode == 0
    assert json.loads(result.stdout)["services"][0]["status"] == "blocked"
    assert not (tmp_path / "client").exists()


def test_cli_combines_piped_operations_with_a_file_schema(tmp_path):
    """Normalization merges piped operations with a saved schema into a ready GraphQL service."""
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


def test_merge_input_budget_stops_reading_before_all_inputs_accumulate(tmp_path, monkeypatch):
    """Two individually valid bundles exceeding the combined byte limit produce no merged output."""
    from types import SimpleNamespace

    from website_client import pipeline

    content = encoded(graphql_bundle())
    first_bundle_path, second_bundle_path = tmp_path / "first.json", tmp_path / "second.json"
    first_bundle_path.write_text(content)
    second_bundle_path.write_text(content)
    # One bundle fits; two must exceed the aggregate input limit.
    single_bundle_with_headroom_bytes = len(content.encode()) + 10
    monkeypatch.setattr(pipeline, "MAX_BUNDLE_BYTES", single_bundle_with_headroom_bytes)
    output = tmp_path / "merged.json"
    options = SimpleNamespace(
        command="normalize",
        input=[str(first_bundle_path), str(second_bundle_path)],
        output=str(output),
        bind_schema=[],
        bind_operations=[],
    )
    with pytest.raises(BrowserError, match="size limit"):
        pipeline.run_offline(options)
    assert not output.exists()


def test_discovery_manifest_preserves_schemas_and_frontend_documents_beyond_har():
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
