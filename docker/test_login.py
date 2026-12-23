"""Verify installed commands against real terminal, browser and HTTPS behavior."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin

from fixture_site import Site
from graphql import get_introspection_query
from terminal_command import Command, eventually

import website_client

NETWORK_CAPTURE_SETTLE_SECONDS = 0.2
LOGIN_NAVIGATION_TIMEOUT_MILLISECONDS = 15_000
LOGIN_SCENARIOS = ("success", "unfinished", "cancelled", "closed", "terminated")
CLIENT_SCENARIOS = {
    "openapi": ("read", "write", "cancel", "redirect"),
    "graphql": ("read", "write", "closed"),
    "operations": ("read", "write", "closed"),
}


@dataclass(frozen=True)
class GeneratedClient:
    kind: str
    executable: Path


def run_program(arguments, *, check=True):
    """Capture build output; the interactive commands use Command instead."""
    return subprocess.run(
        arguments,
        check=check,
        capture_output=True,
        text=True,
    )


def complete_login(command, site):
    """Act as the human through the real password and verification forms."""
    command.fill('input[name="username"]', site.secrets["username"])
    command.fill('input[name="password"]', site.secrets["password"])
    command.click()
    command.fill('input[name="code"]', site.secrets["code"])
    command.click()
    command.connection.page.wait_for_url(site.url, timeout=LOGIN_NAVIGATION_TIMEOUT_MILLISECONDS)


def assert_no_credentials(value, site):
    """Fail if output or exported content contains any fixture credential."""
    for secret in site.secrets.values():
        assert secret not in value


def close_browser(command):
    """Close the owned browser, tolerating the disconnect caused by shutdown."""
    try:
        command.connection.call("Browser.close")
    except Exception:
        # Closing Chrome can disconnect the driver before the reply arrives.
        pass


def verify_login_scenario(site, scenario):
    """Exercise one login outcome and check exit status, redaction and browser cleanup."""
    site.counts = dict.fromkeys(site.counts, 0)
    command = Command(site)
    try:
        eventually(command.ready)
        command.connect()
        eventually(lambda: command.node('input[name="username"]'))

        if scenario == "success":
            complete_login(command, site)
            os.write(command.terminal, b"\n")
        elif scenario == "unfinished":
            os.write(command.terminal, b"\n")
        elif scenario == "cancelled":
            os.write(command.terminal, b"\x03")
        elif scenario == "terminated":
            os.kill(command.pid, signal.SIGTERM)
        else:
            close_browser(command)

        exit_code = command.wait()
        if scenario == "success":
            assert exit_code == 0, command.output
            assert '"sessionReady": true' in command.output
            assert '"apiVerified": false' in command.output
            assert site.counts == {"password": 1, "mfa": 1, "app": 1}
        else:
            assert exit_code != 0, command.output

        assert_no_credentials(command.output, site)
        command.cleanup_verified()
        print(f"PASS installed Python CLI: {scenario}", flush=True)
    finally:
        command.stop()


def capture_urls(site):
    """Return fixture read URLs covering schemas, operations and a secret query value."""
    base_url = site.url.rsplit("/", 1)[0]
    query_parameters = {
        "operationName": "GetItem",
        "query": "query GetItem($id: ID!) { item(id: $id) { id name } }",
        "variables": '{"id":"7"}',
    }
    introspection_parameters = {
        "operationName": "IntrospectionQuery",
        "query": get_introspection_query(),
    }
    return [
        base_url + "/items/7?search=" + site.secrets["password"],
        base_url + "/openapi.json",
        base_url + "/graphql?" + urlencode(query_parameters),
        base_url + "/graphql?" + urlencode(introspection_parameters),
    ]


def verify_capture(site, root):
    """Return a capture directory after proving passive recording, redaction and HAR import."""
    capture_output = root / "capture"
    command = Command(site, discover_output=capture_output)
    try:
        eventually(command.ready)
        command.connect()
        complete_login(command, site)
        os.write(command.terminal, b"\n")

        def capturing():
            """Poll terminal output for capture startup while asserting the process remains alive."""
            command.pump()
            assert command.status is None, command.output
            return "Capture started." in command.output

        try:
            eventually(capturing)
        except AssertionError:
            raise AssertionError("Capture did not start: " + command.output) from None
        initial_read_count = site.api_reads
        urls = capture_urls(site)
        for expected_read_count, url in enumerate(urls, initial_read_count + 1):
            command.connection.call("Page.navigate", {"url": url})
            eventually(lambda: site.api_reads == expected_read_count)
            # Let completed-response events reach the recorder before navigating.
            time.sleep(NETWORK_CAPTURE_SETTLE_SECONDS)

        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        assert site.api_reads == initial_read_count + len(urls), "Discovery replayed an API request"
        command.cleanup_verified()

        report = json.loads((capture_output / "discovery.json").read_text())
        assert report["source"] == "browser"
        assert report["liveVerified"] is False
        assert report["harEntries"] >= len(urls), report
        assert list(capture_output.glob("openapi-downloaded-*.json"))
        assert list(capture_output.glob("graphql-schema-downloaded-*.graphql"))
        assert list(capture_output.glob("operations-*.graphql"))
        for output_file in capture_output.iterdir():
            assert_no_credentials(output_file.read_text(), site)

        run_program(
            [
                shutil.which("website-client"),
                "discover",
                "--har",
                str(capture_output / "capture.har"),
                "--output",
                str(root / "offline"),
            ]
        )
        assert (root / "offline/discovery.json").exists()
        print(
            "PASS installed Python CLI: authenticated capture and offline HAR import",
            flush=True,
        )
        return capture_output
    finally:
        command.stop()


def generate_and_install_client(kind: str, capture_output: Path, root: Path) -> GeneratedClient:
    """Generate and install a wheel with only its declared runtime dependencies.

    Args:
        kind: Client variant, one of openapi, graphql or operations.
        capture_output: Directory containing the original discovery manifest.
        root: Directory for the normalized manifest, project and installation.

    Returns:
        The client variant and its installed executable path.
    """
    from website_client.discovery_manifest import read_manifest, write_manifest
    from website_client.discovery_manifest.records import Kind, Protocol, Status

    project = root / (kind + "-client")
    if kind == "operations":
        captured = read_manifest(capture_output)
        operations_only = replace(
            captured,
            services=tuple(replace(item, schema_artifact=None) for item in captured.services if item.protocol is Protocol.GRAPHQL),
            artifacts=tuple(item for item in captured.artifacts if item.kind not in {Kind.GRAPHQL_SCHEMA, Kind.OPENAPI}),
        )
        capture_output = root / "operations-only-manifest.json"
        write_manifest(operations_only, capture_output)
    name = "fixture-" + kind
    arguments = [
        shutil.which("website-client"),
        "generate",
        "--name",
        name,
        "--output",
        str(project),
    ]
    normalized = root / (kind + "-contracts.json")
    run_program(
        [
            shutil.which("website-client"),
            "normalize",
            "--input",
            str(capture_output),
            "--output",
            str(normalized),
        ]
    )
    manifest = read_manifest(normalized)
    protocol = Protocol.OPENAPI if kind == "openapi" else Protocol.GRAPHQL
    target = next(item for item in manifest.services if item.protocol is protocol and item.status is Status.READY)
    arguments += ["--manifest", str(normalized), "--service", target.id]
    run_program(arguments)
    report = json.loads((project / "generation.json").read_text())
    lineage = report["lineage"]
    if kind == "operations":
        assert (
            report["generationMode"] == "operation-documents"
        ), f"Expected operation-documents mode after removing the schema, got {report['generationMode']!r}."
        assert report["schemaValidated"] is False, "The report must record that generation ran without GraphQL schema validation."
    assert lineage["service"]["id"] == target.id, "The generation report must identify the selected service."
    assert lineage["sourceManifests"], "The generation report must identify the source manifests."
    environment = root / (kind + "-installed")
    install_generated_wheel(project, environment)
    executable = environment / "bin" / name
    help_result = run_program([str(executable), "--help"])
    read_operation = "get_item" if kind == "openapi" else "GetItem"
    assert read_operation in help_result.stdout, f"The installed {kind} CLI help is missing {read_operation!r}. Help output: {help_result.stdout}"
    print(
        f"PASS installed generated Python client: {kind} wheel and endpoint help",
        flush=True,
    )
    return GeneratedClient(kind=kind, executable=executable)


def install_generated_wheel(project, environment):
    """Install the generated client in an independent, offline environment."""
    run_program(
        [
            "poetry",
            "--directory",
            str(project),
            "build",
            "--format",
            "wheel",
        ]
    )

    run_program([sys.executable, "-m", "venv", str(environment)])
    runtime_python = environment / "bin/python"
    wheel = next((project / "dist").glob("*.whl"))
    run_program(
        [
            str(runtime_python),
            "-m",
            "pip",
            "install",
            "--no-index",
            "--find-links",
            "/opt/client-wheels",
            str(wheel),
        ]
    )

    runtime_check = Path(__file__).with_name("check_installed_runtime.py")
    run_program([str(runtime_python), str(runtime_check)])


def verify_self_discovery(site, root, *, disabled=False):
    """Return discovery output after checking schema probes, budgets and absence of writes."""
    output = root / ("automatic-disabled" if disabled else "automatic")
    site.self_discovery = True
    site.introspection_disabled = disabled
    writes_before = site.api_writes
    introspection_before = site.introspection_reads
    command = Command(
        site,
        args=[
            "discover",
            "--url",
            site.url,
            "--auto",
            "--observe-seconds",
            "1",
            "--max-probes",
            "8",
            "--output",
            str(output),
            "--browser",
            "chromium",
            "--browser-path",
            "/work/docker/test-chromium.sh",
        ],
    )
    try:
        eventually(command.ready)
        command.connect()
        complete_login(command, site)
        os.write(command.terminal, b"\n")
        # Automatic discovery needs only the login confirmation, unlike capture.
        assert command.wait() == 0, command.output
        command.cleanup_verified()
        report = json.loads((output / "self-discovery.json").read_text())
        assert len(report["probes"]) <= 8
        graphql_probe = next(item for item in report["probes"] if item["kind"] == "graphql")
        assert graphql_probe["outcome"] == ("schema_unavailable" if disabled else "found")
        assert bool(list(output.glob("graphql-schema-downloaded-*.graphql"))) is not disabled
        assert list(output.glob("openapi-downloaded-*.json"))
        assert site.introspection_reads == introspection_before + 1
        assert site.api_writes == writes_before
        assert site.redirect_hits == 0
        for output_file in output.iterdir():
            assert_no_credentials(output_file.read_text(), site)
        print(
            "PASS automatic schema discovery: " + ("introspection disabled" if disabled else "OpenAPI and GraphQL"),
            flush=True,
        )
        return output
    finally:
        command.stop()
        site.self_discovery = False
        site.introspection_disabled = False


def operation_inputs(kind, scenario):
    """Return the operation name and JSON inputs for a protocol-specific fixture scenario."""
    if scenario == "write":
        if kind == "openapi":
            return "create_item", {"body": {"name": "Created"}}
        return "CreateItem", {"name": "Created"}

    if kind == "openapi":
        # Item 7 is the normal fixture; item 8 intentionally returns a redirect.
        item_id = 8 if scenario == "redirect" else 7
        return "get_item", {"item_id": item_id}
    return "GetItem", {"id": "7"}


def verify_exploration(site: Site, root: Path, *, limited: bool = False) -> Path:
    """Run discovery and return its output directory after checking safe exploration.

    Args:
        site: Disposable backend that counts writes and form submissions.
        root: Parent directory for the discovery output.
        limited: Restrict exploration to one page to verify the page budget.
    """
    output = root / ("explore-limited" if limited else "explore")
    site.exploration = True
    submissions_before = site.redirect_hits
    writes_before = site.api_writes
    command = Command(
        site,
        args=[
            "discover",
            "--url",
            site.url,
            "--explore",
            "--max-pages",
            "1" if limited else "8",
            "--max-actions",
            "12",
            "--explore-seconds",
            "20",
            "--max-probes",
            "8",
            "--output",
            str(output),
            "--browser",
            "chromium",
            "--browser-path",
            "/work/docker/test-chromium.sh",
        ],
    )
    try:
        eventually(command.ready)
        command.connect()
        complete_login(command, site)
        os.write(command.terminal, b"\n")
        assert command.wait() == 0, command.output
        command.cleanup_verified()
        report = json.loads((output / "exploration.json").read_text())
        assert len(report["pages"]) <= (1 if limited else 8)
        assert len(report["actions"]) <= 12
        assert site.api_writes == writes_before, "Exploration changed the backend write count"
        assert site.redirect_hits == submissions_before, "A reports form fired a submit event"
        assert report["formsSubmitted"] is False, "Exploration reported a form submission"
        assert site.logout_hits == 0
        if limited:
            assert report["queuedPagesNotVisited"] > 0
        else:
            urls = [item["url"] for item in report["pages"]]
            assert any("/reports/details" in value for value in urls), report
            assert any("/records?" in value for value in urls), report
            assert {item["kind"] for item in report["actions"]} >= {
                "menu",
                "form_dialog",
                "tab",
                "pagination",
            }, report
            assert_report_forms(report["forms"], site.url)
            operations = [item for module in report["frontendModules"] for item in module["operations"]]
            assert any(item["name"] == "CreateItem" and item["kind"] == "mutation" and item["executed"] is False for item in operations)
            assert any(item["method"] == "POST" for item in report["blockedRequests"]), report
            assert sum(item["method"] == "POST" for item in report["blockedRequests"]) >= 3, report
            assert any(item["method"] == "WebSocket" for item in report["blockedRequests"]), report
            assert "mutation CreateItem" in (output / "operations.graphql").read_text()
            assert list(output.glob("graphql-schema-downloaded-*.graphql"))
        for output_file in output.iterdir():
            text = output_file.read_text()
            assert_no_credentials(text, site)
            assert "do-not-export-form-value" not in text
            assert "do-not-export-hidden-token" not in text
            assert "do-not-export-option-value" not in text, output_file.name
            assert "do-not-export-option-label" not in text, output_file.name
        print(
            "PASS algorithmic exploration: " + ("page budget" if limited else "navigation, forms, declarations and blocked writes"),
            flush=True,
        )
        return output
    finally:
        command.stop()
        site.exploration = False


def assert_report_forms(forms: list[dict[str, Any]], site_url: str) -> None:
    """Check that unsubmitted report forms retain constraints and effective encodings.

    Args:
        forms: Form declarations from the exploration report.
        site_url: Fixture dashboard URL used to resolve expected actions.
    """
    by_action = {form["action"]: form for form in forms}
    items_url = urljoin(site_url, "/items")
    expense = by_action[items_url]
    assert expense["method"] == "POST", expense["method"]
    assert expense["enctype"] == "multipart/form-data", expense["enctype"]
    expected_submitters = [
        (items_url, "POST", "multipart/form-data"),
        (urljoin(site_url, "/preview"), "GET", "text/plain"),
    ]
    observed_submitters = [(button["action"], button["method"], button.get("enctype")) for button in expense["submitters"]]
    assert observed_submitters == expected_submitters, (expected_submitters, observed_submitters)

    fields = {field["name"]: field for field in expense["fields"]}
    receipt = fields["receipt"]
    assert receipt["type"] == "file" and receipt["required"], receipt
    assert receipt["accept"] == "application/pdf", receipt
    assert fields["name"]["maxlength"] == "80" and fields["name"]["required"], fields["name"]
    assert fields["category"]["element"] == "select" and fields["category"]["required"], fields["category"]

    default_encoding = "application/x-www-form-urlencoded"
    for path in ("/filter", "/summary", "/export"):
        form = by_action[urljoin(site_url, path)]
        expected_encoding = "text/plain" if path == "/export" else default_encoding
        assert form["enctype"] == expected_encoding, (path, expected_encoding, form["enctype"])
        observed_encodings = [button.get("enctype") for button in form["submitters"]]
        assert observed_encodings == [default_encoding], (path, default_encoding, observed_encodings)

    for form in forms:
        assert form["executed"] is False, form["action"]
        for button in form["submitters"]:
            assert button["executed"] is False, button["action"]


def generated_arguments(client, site, scenario, root):
    """Write scenario inputs and return CLI arguments, verifying writes need confirmation."""
    operation, inputs = operation_inputs(client.kind, scenario)
    input_path = root / f"{client.kind}-{scenario}.json"
    input_path.write_text(json.dumps(inputs))
    base_url = site.url.rsplit("/", 1)[0]
    endpoint_url = base_url if client.kind == "openapi" else base_url + "/graphql"

    arguments = [
        operation,
        "--url",
        endpoint_url,
        "--input",
        str(input_path),
        "--login",
        "--login-url",
        site.url,
        "--browser",
        "chromium",
        "--browser-path",
        "/work/docker/test-chromium.sh",
    ]
    if scenario == "write":
        # This must fail before login, even with valid inputs and browser flags.
        denied = run_program([str(client.executable), *arguments], check=False)
        assert denied.returncode != 0
        assert "requires --confirm-write" in denied.stderr
        arguments += ["--confirm-write", operation]
    return arguments


def assert_generated_request_counts(site, scenario, reads_before, writes_before):
    """Assert scenario-specific read/write counts and that redirects were never followed."""
    expected_reads = 1 if scenario in {"read", "redirect"} else 0
    expected_writes = 1 if scenario == "write" else 0
    assert site.api_reads == reads_before + expected_reads
    assert site.api_writes == writes_before + expected_writes
    assert site.redirect_hits == 0


def verify_generated_scenario(client, site, scenario, root):
    """Run a generated client through login and verify its result, request counts and cleanup."""
    arguments = generated_arguments(client, site, scenario, root)
    reads_before = site.api_reads
    writes_before = site.api_writes
    command = Command(site, executable=str(client.executable), args=arguments)
    try:
        eventually(command.ready)
        command.connect()
        if scenario == "cancel":
            os.write(command.terminal, b"\x03")
        elif scenario == "closed":
            close_browser(command)
        else:
            complete_login(command, site)
            os.write(command.terminal, b"\n")

        exit_code = command.wait()
        if scenario in {"read", "write"}:
            assert exit_code == 0, command.output
            assert '"id":' in command.output
        else:
            assert exit_code != 0, command.output

        assert_generated_request_counts(
            site,
            scenario,
            reads_before,
            writes_before,
        )
        assert_no_credentials(command.output, site)
        command.cleanup_verified()
        print(
            f"PASS generated browser login: {client.kind} {scenario}",
            flush=True,
        )
    finally:
        command.stop()


def assert_container_environment():
    """Require an unprivileged Linux container using the installed package without Docker access."""
    assert sys.platform == "linux"
    assert os.getuid() != 0
    assert not Path("/var/run/docker.sock").exists()
    assert not str(Path(website_client.__file__)).startswith("/work/src")


def main():
    """Run installed-command, browser, generated-client and pipeline checks against one HTTPS fixture."""
    assert_container_environment()
    with tempfile.TemporaryDirectory(prefix="website-client-fixture-") as directory:
        root = Path(directory)
        site = Site(root)
        try:
            for scenario in LOGIN_SCENARIOS:
                verify_login_scenario(site, scenario)

            verify_capture(site, root)
            capture_output = verify_self_discovery(site, root)
            verify_self_discovery(site, root, disabled=True)
            capture_output = verify_exploration(site, root)
            verify_exploration(site, root, limited=True)
            # The old directory is removed. Client generation can only use the
            # copied manifest, with no accidental dependency on loose files.
            portable = root / "portable-walk.json"
            shutil.copyfile(capture_output / "manifest.json", portable)
            shutil.rmtree(capture_output)
            capture_output = portable
            for kind, scenarios in CLIENT_SCENARIOS.items():
                client = generate_and_install_client(kind, capture_output, root)
                for scenario in scenarios:
                    verify_generated_scenario(client, site, scenario, root)
            from pipeline_scenarios import verify_browser_pipeline, verify_external_pipeline

            verify_external_pipeline(root)
            verify_browser_pipeline(site, root, complete_login, assert_no_credentials)
        finally:
            site.close()


if __name__ == "__main__":
    main()
