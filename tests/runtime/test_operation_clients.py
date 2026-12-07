"""Captured operations generate independently installable clients without schemas."""

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from website_client.discovery_manifest import write_manifest
from website_client.discovery_manifest.records import Artifact, Manifest, Service
from website_client.pipeline import generate_from_manifest

DOC = (Path(__file__).resolve().parents[1] / "fixtures/captured-operations.graphql").read_text()


def manifest(tmp_path: Path, text: str = DOC, *, observed: bool = False) -> Path:
    """Write an operation-only manifest and return the path to its manifest JSON.

    Args:
        tmp_path: Temporary directory in which to save the manifest.
        text: GraphQL operation document to put in the manifest.
        observed: Include a report of the captured Find request.
    """
    item = Artifact.create("operations.graphql", "graphql-operations", text, "external")
    documents = [item]
    if observed:
        data = {
            "endpoints": [
                {
                    "origin": "https://example.test",
                    "path": "/graphql",
                    "method": "POST",
                    "queryParameters": ["operationName"],
                    "graphql": {"name": "Find"},
                }
            ]
        }
        documents.append(Artifact.create("discovery.json", "report", json.dumps(data), "report"))
    path = tmp_path / "manifest.json"
    target = Service.create("graphql", "https://example.test/graphql", operations=(item.id,))
    write_manifest(Manifest.create(tuple(documents), (target,)), path)
    return path


def generated_files(directory):
    """Read generated file bytes by relative path so output directories can be compared."""
    return {str(path.relative_to(directory)): path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def assert_generated_cli_help_and_write_confirmation(output):
    """Check generated CLI variable help and rejection of a mutation without confirmation."""
    environment = {**os.environ, "PYTHONPATH": str(output)}
    help_result = subprocess.run(
        [sys.executable, "-m", "captured_client._cli", "Find", "--help"],
        env=environment,
        capture_output=True,
        text=True,
    )

    assert help_result.returncode == 0
    assert "id: ID! (required)" in help_result.stdout
    assert "limit: Int! (optional" in help_result.stdout

    unconfirmed_write_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "captured_client._cli",
            "Create",
            "--url",
            "https://example.test/graphql",
        ],
        env=environment,
        capture_output=True,
        text=True,
    )

    assert unconfirmed_write_result.returncode != 0
    assert "--confirm-write Create" in unconfirmed_write_result.stderr


def assert_read_variables_and_write_guards(client, captured_requests):
    """Check omitted versus null variables and reject writes or invalid inputs before sending."""
    find_result = client.find(id="7")
    first_request_payload = json.loads(captured_requests[-1].content)

    assert find_result == {"result": {"id": "7"}}
    assert first_request_payload["variables"] == {"id": "7"}
    assert captured_requests[-1].url.params["operationName"] == "Find"

    client.find(id="7", label=None)

    assert json.loads(captured_requests[-1].content)["variables"]["label"] is None

    with pytest.raises(ValueError, match="allow_writes"):
        client.create(input={"name": "Example"})

    assert len(captured_requests) == 2

    with pytest.raises(ValueError):
        client.find(id="7", limit=None)

    assert len(captured_requests) == 2


def test_generated_methods_send_exact_requests_and_guard_mutations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Generated methods preserve variables and require write confirmation.

    Args:
        tmp_path: Temporary directory for the manifest and generated projects.
        monkeypatch: Adds the generated package to the Python import path.
    """
    output = tmp_path / "client"
    report = generate_from_manifest(manifest(tmp_path, observed=True), output, "captured-client")

    assert report["generationMode"] == "operation-documents", "A manifest containing captured operations alone must use operation-document generation."
    assert report["schemaValidated"] is False, "The report must disclose that the operation documents had no schema validation."
    assert report["lineage"]["schemaArtifact"] is None, "The report must contain no schema reference when the manifest has no schema."

    monkeypatch.syspath_prepend(str(output))
    module = importlib.import_module("captured_client.client")
    captured_requests = []

    def respond(request):
        """Record the request and return a successful GraphQL result for the generated method."""
        captured_requests.append(request)
        return httpx.Response(200, json={"data": {"result": {"id": "7"}}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        with module.Client("https://example.test/graphql", http_client=transport) as client:
            assert_read_variables_and_write_guards(client, captured_requests)
        with module.Client("https://example.test/graphql", http_client=transport, allow_writes=True) as client:
            client.create(input={"name": "Example"})

            assert json.loads(captured_requests[-1].content)["operationName"] == "Create", "The confirmed write must send the Create operation."

    assert_generated_cli_help_and_write_confirmation(output)


def test_generated_clients_reject_the_live_tab_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The generated Python and CLI interfaces do not accept the retired browser option.

    Args:
        tmp_path: Temporary directory for the operation manifest and generated client.
        monkeypatch: Makes the generated package importable for the duration of the test.
    """
    output = tmp_path / "client"
    source = manifest(tmp_path, "query ListRecords { records { id } }")
    generate_from_manifest(source, output, "record-client")
    monkeypatch.syspath_prepend(str(output))
    module = importlib.import_module("record_client.client")

    with pytest.raises(TypeError, match="browser_handoff"):
        module.Client("https://example.test/graphql", browser_handoff=True)
    rejected = subprocess.run(
        [sys.executable, "-m", "record_client._cli", "ListRecords", "--url", "https://example.test/graphql", "--browser-handoff"],
        cwd=output,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert rejected.returncode == 2, f"Expected exit 2 for the unsupported browser handoff argument, got {rejected.returncode}: {rejected.stderr}"
    assert (
        "unrecognized arguments: --browser-handoff" in rejected.stderr
    ), f"The CLI must name the rejected browser handoff argument. Error output: {rejected.stderr}"


def test_operation_only_import_normalize_generate_pipe(tmp_path):
    """Operation documents pass through import, normalization, and generation using standard-input pipes."""
    cli = [sys.executable, "-m", "website_client.cli"]
    imported = subprocess.run(
        cli + ["import", "--operations", "-", "--endpoint", "https://example.test/graphql"],
        input=DOC,
        text=True,
        capture_output=True,
    )

    assert imported.returncode == 0, imported.stderr

    normalized = subprocess.run(
        cli + ["normalize", "--input", "-"],
        input=imported.stdout,
        text=True,
        capture_output=True,
    )

    assert normalized.returncode == 0, normalized.stderr

    generated = subprocess.run(
        cli
        + [
            "generate",
            "--manifest",
            "-",
            "--name",
            "piped-operations",
            "--output",
            str(tmp_path / "client"),
        ],
        input=normalized.stdout,
        text=True,
        capture_output=True,
    )

    assert generated.returncode == 0, generated.stderr
    assert json.loads(generated.stdout)["generationMode"] == "operation-documents"


def test_get_requests_preserve_variables_and_do_not_follow_redirects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An observed GET operation encodes its variables and reports a redirect after exactly one request.

    Args:
        tmp_path: Temporary directory for the source manifest and generated client.
        monkeypatch: Replaces the generated client's transport with the test HTTP responder.
    """
    source = manifest(tmp_path, observed=True)
    data = json.loads(source.read_text())
    report = next(item for item in data["artifacts"] if item["name"] == "discovery.json")
    evidence = json.loads(report["content"])
    evidence["endpoints"][0]["method"] = "GET"
    replacement = Artifact.create("discovery.json", "report", json.dumps(evidence), "report")
    replacement_document = replacement.to_dict()
    data["artifacts"] = [replacement_document if item["id"] == report["id"] else item for item in data["artifacts"]]
    source.write_text(json.dumps(data))
    output = tmp_path / "get-client"
    generate_from_manifest(source, output, "observed-get")
    monkeypatch.syspath_prepend(str(output))
    Client = importlib.import_module("observed_get.client").Client
    captured_requests = []

    def respond(request):
        """Return a cross-origin redirect so any follow-up request appears in the call log."""
        captured_requests.append(request)
        return httpx.Response(302, headers={"location": "https://other.test/"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with Client("https://example.test/graphql", http_client=http) as client:
            with pytest.raises(RuntimeError, match="non-success"):
                client.find(id="7")

    assert len(captured_requests) == 1, f"The client must stop at the redirect after one GET, got {len(captured_requests)} requests."
    assert captured_requests[0].method == "GET", "The generated request must preserve the captured GET method."
    assert json.loads(captured_requests[0].url.params["variables"]) == {
        "id": "7"
    }, "The GET request must encode the supplied ID in the variables query parameter."
    assert captured_requests[0].url.params["operationName"] == "Find", "The GET request must retain the recorded Find operationName query parameter."


def test_partial_graphql_errors_fail_without_retry_or_server_message_leaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Partial GraphQL errors fail once without leaking server text. The CLI rejects null inputs.

    Args:
        tmp_path: Temporary directory for the manifest and generated projects.
        monkeypatch: Adds the generated package to the Python import path.
    """
    output = tmp_path / "error-client"
    generate_from_manifest(manifest(tmp_path), output, "failed-operation")
    monkeypatch.syspath_prepend(str(output))
    Client = importlib.import_module("failed_operation.client").Client
    captured_requests = []

    def respond(request):
        """Return partial data and a private error message to exercise GraphQL failure handling."""
        captured_requests.append(request)
        return httpx.Response(
            200,
            json={
                "data": {"partial": True},
                "errors": [{"message": "do-not-print-private-server-data"}],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with Client("https://example.test/graphql", http_client=http) as client:
            with pytest.raises(RuntimeError) as error:
                client.find(id="7")

    assert len(captured_requests) == 1, f"Partial GraphQL errors must stop after one request, got {len(captured_requests)} requests."
    assert "do-not-print" not in str(error.value), "The client error must omit the private message returned by the server."

    bad = tmp_path / "bad.json"
    bad.write_text('{"id": null}')
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "failed_operation._cli",
            "Find",
            "--url",
            "http://127.0.0.1:1",
            "--input",
            str(bad),
        ],
        env={**os.environ, "PYTHONPATH": str(output)},
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode != 0, "The CLI must fail when a required write variable is explicitly null."
    assert "Input must satisfy its non-null" in result.stderr, f"The CLI error must explain the non-null variable constraint. Error output: {result.stderr}"
    assert "may have succeeded" not in result.stderr, "The CLI must not report an uncertain write when validation prevented the request."


def test_cli_failure_reports_safe_http_status_and_browser_reason(capsys):
    """CLI failures show the HTTP status or safe browser reason while suppressing private response text."""
    from website_client.browser import BrowserError
    from website_client.client_cli import RequestState, show_failure
    from website_client.operation_runtime import OperationError

    state = RequestState(started=True)

    show_failure(OperationError("private-response", http_status=403), state)
    http_failure_output = capsys.readouterr().err

    assert "403" in http_failure_output
    assert "private-response" not in http_failure_output

    show_failure(BrowserError("Browser request redirects are blocked."), state)
    browser_failure_output = capsys.readouterr().err

    assert "redirects are blocked" in browser_failure_output


def test_generation_documents_public_methods_and_repeats_exactly(tmp_path: Path) -> None:
    """Repeated generation produces identical files and documents the client methods.

    Args:
        tmp_path: Temporary directory for the manifest and generated projects.
    """
    import ast

    source = manifest(tmp_path)
    first_output = tmp_path / "first"
    second_output = tmp_path / "second"

    generate_from_manifest(source, first_output, "documented-client")
    generate_from_manifest(source, second_output, "documented-client")

    assert generated_files(first_output) == generated_files(
        second_output
    ), "Generating twice from the same manifest must produce the same paths and file bytes."

    tree = ast.parse((first_output / "documented_client/client.py").read_text())
    client = next((node for node in tree.body if isinstance(node, ast.ClassDef)), None)

    assert client is not None, "The generated client.py must define a client class."
    client_docstring = ast.get_docstring(client) or ""
    assert "context manager" in client_docstring, "The generated Client docstring must explain context manager usage."

    methods = {node.name: ast.get_docstring(node) for node in client.body if isinstance(node, ast.FunctionDef)}

    assert all(methods.values()), "Every public generated method must have a docstring."
    assert "find" in methods, "The generated client must expose the Find operation as find()."
    assert "create" in methods, "The generated client must expose the Create operation as create()."
    assert "GraphQL $id: ID!. Required." in methods["find"], "The Find docstring must identify the required GraphQL ID parameter."
    assert "Defaults to UNSET" in methods["find"], "The Find docstring must explain the default for an omitted optional parameter."
    assert "not validated without a server schema" in methods["find"], "The Find docstring must disclose that no server schema validated the response."
    assert "allow_writes=True" in methods["create"], "The Create docstring must explain how to allow the write explicitly."
    assert "No automatic retry" in methods["create"], "The Create docstring must explain that the client will not retry a failed write."
