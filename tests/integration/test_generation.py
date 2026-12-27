import hashlib
import http.server
import importlib
import inspect
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4
from zipfile import ZipFile

import pytest
from graphql import build_schema, graphql_sync

from tests.support.package_privacy import assert_excludes_samples, assert_project_excludes_samples, record_definition
from website_client.browser import BrowserError
from website_client.generation import generate, generate_openapi_client

HELP_TIMEOUT_SECONDS = 20
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    """Run both upstream generators once and share the resulting packages and reports."""
    generated_root = tmp_path_factory.mktemp("real-generators")
    rest_project, graphql_project = generated_root / "rest", generated_root / "graphql"
    rest_report = generate(rest_project, "sample-rest", openapi=FIXTURES / "openapi.json")
    graphql_report = generate(
        graphql_project,
        "sample-graphql",
        schema=FIXTURES / "schema.graphql",
        operations=FIXTURES / "operations.graphql",
    )
    return rest_project, graphql_project, rest_report, graphql_report


@pytest.fixture
def service():
    """Serve REST and GraphQL responses locally and expose counters for actual reads and writes."""
    counts = {"reads": 0, "writes": 0}
    schema = build_schema((FIXTURES / "schema.graphql").read_text())
    graphql_resolvers = {
        "item": lambda _info, id: {"id": id, "name": "Example"},
        "createItem": lambda _info, name: {"id": "2", "name": name},
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            """Keep routine HTTP server logs out of the test output."""
            pass

        def send(self, response_body, status=200):
            """Encode the fixture response as JSON with the supplied HTTP status."""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response_body).encode())

        def do_GET(self):
            """Record a read and return the numeric item ID from the requested path."""
            counts["reads"] += 1
            self.send({"id": int(self.path.rsplit("/", 1)[-1]), "name": "Example"})

        def do_POST(self):
            """Execute GraphQL against the fixture schema or verify and count a REST create request."""
            request_body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/graphql":
                counter_name = "writes" if "mutation" in request_body["query"] else "reads"
                counts[counter_name] += 1
                self.send(
                    graphql_sync(
                        schema,
                        request_body["query"],
                        root_value=graphql_resolvers,
                        variable_values=request_body.get("variables"),
                    ).formatted
                )
            else:
                assert request_body == {"name": "Created"}
                counts["writes"] += 1
                self.send({"id": 2}, 201)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", counts
    server.shutdown()
    server.server_close()


def command(project, package, args, stdin=None):
    """Run the generated CLI in a subprocess with its project on the import path."""
    environment = {**os.environ, "PYTHONPATH": str(project)}
    return subprocess.run(
        [sys.executable, "-m", package + "._cli", *args],
        env=environment,
        capture_output=True,
        text=True,
        input=stdin,
        timeout=20,
    )


def test_real_upstream_generators_emit_standalone_packages(generated: tuple[Path, Path, dict[str, object], dict[str, object]]) -> None:
    """REST and GraphQL generation bundle their runtime files without importing the generator package.

    Args:
        generated: Both generated projects and the result reports from the REST and GraphQL generators.
    """
    rest_project, graphql_project, rest_report, graphql_report = generated
    assert rest_report["generator"] == "openapi-python-client"
    assert graphql_report["generator"] == "ariadne-codegen"
    # Both browser operations use packaged source rather than inline JavaScript.
    runtime_sources = Path(__file__).resolve().parents[2] / "src/website_client"
    runtime_assets = ("dashboard_links.js", "browser_fetch.js")
    for project, package_name in ((rest_project, "sample_rest"), (graphql_project, "sample_graphql")):
        assert (project / "pyproject.toml").exists()
        assert not (project / package_name / "self_discovery.py").exists()
        assert all("_SchemaProbeTransport" not in path.read_text() for path in project.rglob("*.py"))
        bundled_assets = {project / package_name / asset for asset in runtime_assets}
        assert set(project.rglob("*.js")) == bundled_assets
        for asset in runtime_assets:
            assert (project / package_name / asset).read_bytes() == (runtime_sources / asset).read_bytes()
        assert all("import website_client" not in path.read_text() for path in project.rglob("*.py"))
        assert "playwright" in (project / "pyproject.toml").read_text()
    assert (graphql_project / "sample_graphql/client.py").exists()
    assert (rest_project / "sample_rest/api/default/get_item.py").exists()


@pytest.mark.skipif(not Path("/opt/client-wheels").is_dir(), reason="Requires the offline wheel cache in the Docker test image")
def test_openapi_package_excludes_private_samples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exclude samples from the project, wheel and installed help while retaining typed inputs.

    Args:
        tmp_path: Temporary directory for the generated project and installed wheel.
        monkeypatch: Isolates the offline installer and imports the installed SDK.
    """
    # Use distinct random markers to detect either source of private content.
    credential = uuid4().hex
    account = uuid4().hex
    samples = (credential.encode(), account.encode())
    safe_help = "Filter records by label."
    source = record_definition_with_samples(credential, account, safe_help)
    original_digest = hashlib.sha256(source.encode()).hexdigest()
    project = tmp_path / "generated"
    environment = tmp_path / "installed"

    # Exercise the same wheel and command that a client user receives.
    report = generate_openapi_client(project, "private-record-client", source, website="https://example.test")
    install_record_client(project, environment, monkeypatch)
    help_result = installed_record_help(environment)

    # Check distribution contents separately from the installed interfaces.
    assert_project_excludes_samples(project, samples)
    assert_wheel_excludes_samples(project, samples)
    assert report["definitionSha256"] == original_digest, "The report must hash the original OpenAPI input."
    assert_record_help(help_result, samples, safe_help)
    assert_installed_record_method(environment, monkeypatch, safe_help)


def record_definition_with_samples(credential: str, account: str, safe_help: str) -> str:
    """Return the record lookup as OpenAPI JSON with synthetic private and public documentation.

    Args:
        credential: Synthetic bearer value for the operation description.
        account: Synthetic subject for a nested response example.
        safe_help: Public description for the optional label filter.
    """
    # Exercise documentation and examples on separate branches of the definition.
    definition = record_definition()
    operation = definition["paths"]["/record"]["get"]
    operation["description"] = f"Authorization: Bearer {credential}"
    operation["parameters"][0]["description"] = safe_help
    content = operation["responses"]["200"]["content"]["application/json"]
    content["examples"] = {"record": {"value": {"subject": account}}}
    return json.dumps(definition)


def install_record_client(project: Path, environment: Path, monkeypatch: pytest.MonkeyPatch, *, fixtures_directory: Path = FIXTURES) -> None:
    """Build the wheel and install it offline, failing if the installer cannot verify its runtime.

    Args:
        project: Generated source directory where the installer builds the wheel.
        environment: New virtual environment for the installed CLI and Python package.
        monkeypatch: Temporarily exposes the installer and removes inherited Python paths.
        fixtures_directory: Test fixtures directory, defaulting to the repository fixtures.
    """
    # The Docker installer checks that the client runs independently of the generator.
    installer_directory = fixtures_directory.parents[1] / "docker"
    monkeypatch.syspath_prepend(str(installer_directory))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    from test_login import install_generated_wheel

    install_generated_wheel(project, environment)


def installed_record_help(environment: Path, *, timeout_seconds: int = HELP_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[bytes]:
    """Return the installed help command's exit status and streams, raising on timeout.

    Args:
        environment: Virtual environment containing the installed record client.
        timeout_seconds: Maximum command duration in seconds. Defaults to 20.
    """
    # Run outside the source tree to exercise the installed entry point.
    command = [environment / "bin/private-record-client", "get-record", "--help"]
    return subprocess.run(command, cwd=environment.parent, capture_output=True, timeout=timeout_seconds)


def assert_wheel_excludes_samples(project: Path, samples: tuple[bytes, ...]) -> None:
    """Inspect each decompressed file in the single wheel built by the installer.

    Args:
        project: Generated project with its wheel in dist.
        samples: Synthetic markers to exclude from file names and contents.
    """
    # A stale or missing wheel must not let the scan pass.
    wheels = list((project / "dist").glob("*.whl"))
    assert len(wheels) == 1, "Expected exactly one wheel for the generated record client."
    with ZipFile(wheels[0]) as wheel:
        members = wheel.infolist()
        files = (member for member in members if not member.is_dir())
        for member in files:
            assert_excludes_samples(member.filename.encode(), samples, "a wheel file name")
            contents = wheel.read(member)
            assert_excludes_samples(contents, samples, member.filename)


def assert_record_help(result: subprocess.CompletedProcess[bytes], samples: tuple[bytes, ...], safe_help: str) -> None:
    """Check that installed help documents both flags without exposing synthetic samples.

    Args:
        result: Exit status and captured bytes from the installed help command.
        samples: Synthetic markers forbidden in either stream.
        safe_help: Label description expected in standard output.
    """
    # Inspect both streams before checking what the user can read on stdout.
    streams = result.stdout + result.stderr
    assert_excludes_samples(streams, samples, "installed help")
    assert result.returncode == 0, "The installed get-record help command failed."

    # Check both flags before testing the optional argument description.
    expected_flags = (b"--a-first", b"--z-last")
    for flag in expected_flags:
        documented_flag = flag in result.stdout
        assert documented_flag, f"Installed help omitted {flag.decode()}."
    documented_filter = safe_help.encode() in result.stdout
    assert documented_filter, "Installed help omitted the public label description."


def assert_installed_record_method(environment: Path, monkeypatch: pytest.MonkeyPatch, safe_help: str) -> None:
    """Check installed typing metadata, required and optional inputs, and method documentation.

    Args:
        environment: Virtual environment containing the installed record client.
        monkeypatch: Temporarily adds the installed package directory to Python's import path.
        safe_help: Description expected in the installed method's documentation.
    """
    # Inspect only the installed package, including its marker for type checkers.
    packages = list(environment.glob("lib/python*/site-packages/private_record_client"))
    assert len(packages) == 1, "Expected one installed private_record_client package."
    package = packages[0]
    typing_marker = package / "py.typed"
    assert typing_marker.is_file(), "The installed client lacks its py.typed marker."

    # Import the public method and compare its callable inputs with the original definition.
    monkeypatch.syspath_prepend(str(package.parent))
    client = importlib.import_module("private_record_client")
    method = client.Client.get_record
    parameters = inspect.signature(method).parameters
    assert parameters["a_first"].annotation is int, "The required collection argument lost its integer type."
    assert parameters["a_first"].default is inspect.Parameter.empty, "The collection argument became optional."
    assert parameters["z_last"].default is not inspect.Parameter.empty, "The label filter became required."

    # The installed docstring should explain the same filter as the command.
    documentation = inspect.getdoc(method) or ""
    documented_filter = safe_help in documentation
    assert documented_filter, "The installed method lost the safe query parameter description."


def test_generated_help_has_actual_inputs_and_write_labels(generated):
    """Generated operation help names required inputs and identifies reads, writes and login options."""
    rest_project, graphql_project, *_ = generated
    for project, package, operation, field in (
        (rest_project, "sample_rest", "get_item", "item_id"),
        (graphql_project, "sample_graphql", "GetItem", "id"),
    ):
        command_result = command(project, package, [operation, "--help"])
        assert command_result.returncode == 0, command_result.stderr
        assert field in command_result.stdout
        assert "required" in command_result.stdout
        assert "READS remote data" in command_result.stdout
        assert "--login" in command_result.stdout
        assert "--login-url" in command_result.stdout
    command_result = command(graphql_project, "sample_graphql", ["CreateItem", "--help"])
    assert "WRITES remote data" in command_result.stdout


def test_generated_openapi_cli_calls_typed_methods_and_guards_writes(generated, service, tmp_path):
    """The REST CLI reads a typed item and sends a create request only after explicit confirmation."""
    rest_project = generated[0]
    service_url, counts = service
    input_path = tmp_path / "input.json"
    input_path.write_text('{"item_id": 7}')
    command_result = command(rest_project, "sample_rest", ["get_item", "--url", service_url, "--input", str(input_path)])
    assert command_result.returncode == 0, command_result.stderr
    assert json.loads(command_result.stdout) == {"id": 7, "name": "Example"}
    assert counts == {"reads": 1, "writes": 0}
    input_path.write_text('{"body": {"name": "Created"}}')
    unconfirmed_write_result = command(rest_project, "sample_rest", ["create_item", "--url", service_url, "--input", str(input_path)])
    assert unconfirmed_write_result.returncode != 0
    assert counts["writes"] == 0
    command_result = command(
        rest_project,
        "sample_rest",
        [
            "create_item",
            "--url",
            service_url,
            "--input",
            str(input_path),
            "--confirm-write",
            "create_item",
        ],
    )
    assert command_result.returncode == 0, command_result.stderr
    assert counts["writes"] == 1


def test_generated_graphql_cli_calls_typed_methods_and_guards_writes(generated, service, tmp_path):
    """The GraphQL CLI reads an item and sends a mutation only after explicit confirmation."""
    graphql_project = generated[1]
    service_url, counts = service
    input_path = tmp_path / "input.json"
    input_path.write_text('{"id": "7"}')
    command_result = command(
        graphql_project,
        "sample_graphql",
        ["GetItem", "--url", service_url + "/graphql", "--input", str(input_path)],
    )
    assert command_result.returncode == 0, command_result.stderr
    assert json.loads(command_result.stdout) == {"item": {"id": "7", "name": "Example"}}
    assert counts == {"reads": 1, "writes": 0}
    input_path.write_text('{"name": "Created"}')
    unconfirmed_write_result = command(
        graphql_project,
        "sample_graphql",
        ["CreateItem", "--url", service_url + "/graphql", "--input", str(input_path)],
    )
    assert unconfirmed_write_result.returncode != 0
    assert counts["writes"] == 0
    command_result = command(
        graphql_project,
        "sample_graphql",
        [
            "CreateItem",
            "--url",
            service_url + "/graphql",
            "--input",
            str(input_path),
            "--confirm-write",
            "CreateItem",
        ],
    )
    assert command_result.returncode == 0, command_result.stderr
    assert counts["writes"] == 1


def test_generation_rejects_existing_output_and_invalid_graphql(tmp_path):
    """Generation preserves existing output and publishes no directory for an invalid GraphQL operation."""
    output = tmp_path / "existing"
    output.mkdir()
    sentinel = output / "keep"
    sentinel.write_text("keep")
    with pytest.raises(BrowserError, match="already exists"):
        generate(output, openapi=FIXTURES / "openapi.json")
    assert sentinel.read_text() == "keep"
    operations = tmp_path / "invalid.graphql"
    operations.write_text("query Invalid { missing }")
    with pytest.raises(BrowserError, match="valid against the schema"):
        generate(
            tmp_path / "invalid",
            schema=FIXTURES / "schema.graphql",
            operations=operations,
        )
    assert not (tmp_path / "invalid").exists()


def test_generated_login_rejects_pipes_and_unconfirmed_writes_before_launch(generated, service, tmp_path, monkeypatch, capsys):
    """Invalid login options report the specific error without opening a browser or calling the backend."""
    rest_project = generated[0]
    service_url, request_counts = service
    input_path = tmp_path / "input.json"
    input_path.write_text('{"item_id": 7}')
    monkeypatch.syspath_prepend(str(rest_project))
    generated_cli = importlib.import_module("sample_rest._cli")
    browser_session = Mock(side_effect=AssertionError("Unexpected browser startup"))
    monkeypatch.setattr("sample_rest.session_http.BrowserSession", browser_session)
    monkeypatch.setattr(sys, "stdin", io.StringIO())

    invalid_invocations = [
        (["get_item", "--input", str(input_path), "--login"], "interactive terminal"),
        (["create_item", "--login"], "requires --confirm-write"),
        (["get_item", "--browser", "chrome"], "Browser options require --login"),
    ]
    for arguments, expected_error in invalid_invocations:
        exit_code = generated_cli.main([*arguments, "--url", service_url])
        error_output = capsys.readouterr().err

        assert exit_code != 0, arguments
        assert expected_error in error_output
        browser_session.assert_not_called()
        assert request_counts == {"reads": 0, "writes": 0}


def test_generated_cli_rejects_oversized_json_before_request(generated, service, tmp_path):
    """JSON input exceeding one MiB fails with a size error before a backend request."""
    service_url, counts = service
    input_path = tmp_path / "oversized.json"
    input_path.write_text(json.dumps({"item_id": 7, "extra": "x" * (1024 * 1024)}))
    command_result = command(
        generated[0],
        "sample_rest",
        ["get_item", "--url", service_url, "--input", str(input_path)],
    )
    assert command_result.returncode != 0
    assert "Input exceeds 1 MiB" in command_result.stderr
    assert counts == {"reads": 0, "writes": 0}


@pytest.mark.parametrize("header_value", ["x" * 65536, "\u20ac" * 24000])
def test_generated_cli_bounds_header_bytes_without_echoing_credentials(generated, service, tmp_path, header_value):
    """Oversized ASCII or Unicode headers fail without exposing credentials or contacting the backend."""
    service_url, counts = service
    input_path = tmp_path / "input.json"
    input_path.write_text('{"item_id": 7}')
    credential_marker = "private-header-value"
    headers = json.dumps({"Authorization": credential_marker + header_value}, ensure_ascii=False)
    command_result = command(
        generated[0],
        "sample_rest",
        ["get_item", "--url", service_url, "--input", str(input_path), "--headers-stdin"],
        stdin=headers,
    )
    assert command_result.returncode != 0
    assert "Headers exceed 64 KiB" in command_result.stderr
    assert credential_marker not in command_result.stdout + command_result.stderr
    assert counts == {"reads": 0, "writes": 0}
