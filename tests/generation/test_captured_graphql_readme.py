"""Document installed GraphQL command names and which callers supply an endpoint."""

import json
import re
from pathlib import Path

from tests.support.api_manifests import graphql_manifest
from website_client.discovery import Discovery
from website_client.discovery_manifest import write_manifest
from website_client.manifest_capture import capture_manifest
from website_client.pipeline import generate_from_manifest


def test_captured_graphql_readme_starts_with_saved_session(tmp_path: Path) -> None:
    """Lead with installed saved-session reads and explain explicit endpoint commands separately.

    Args:
        tmp_path: Temporary directory for the API manifest and generated project.
    """
    website = "https://portal.example.test/dashboard"
    endpoint = "https://records.example.test/graphql"
    discovery = Discovery()
    discovery.add(
        {
            "request": {
                "url": endpoint,
                "method": "POST",
                "postData": {"text": json.dumps({"operationName": "ListRecords", "query": "query ListRecords { records { id } }", "variables": {}})},
            },
            "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"data":{"records":[{"id":"sample"}]}}'}},
        }
    )
    manifest = tmp_path / "manifest.json"
    write_manifest(capture_manifest(discovery, discovery.files("browser", sign_in_url=website)), manifest)
    output = tmp_path / "generated"

    generate_from_manifest(manifest, output, "records-client")

    readme = (output / "README.md").read_text()
    workflows = re.split(r"(?m)(?=^## )", readme)
    assert len(workflows) > 1, "The generated README must contain a setup or usage section."
    _, first_workflow, *other_sections = workflows
    first_heading = first_workflow.splitlines()[0]
    assert "saved session" in first_heading.lower(), f"Expected saved-session instructions first, got heading {first_heading!r}."
    assert (
        "recorded" in first_workflow.lower() and "endpoint" in first_workflow.lower()
    ), "The first workflow must explain that saved-session reads use the recorded endpoint."
    assert re.search(r"(?m)^records-client login\s*$", first_workflow), "The first workflow must show the installed records-client login command."
    assert re.search(r"(?m)^records-client list-records\s*$", first_workflow), "The first workflow must show the installed records-client list-records command."
    assert "from records_client import Client" in first_workflow, "The saved-session Python example must import Client from the generated package."
    assert "Client().list_records()" in first_workflow, "The saved-session Python example must call Client().list_records() without providing an endpoint."
    assert "--url" not in first_workflow, "The default saved-session workflow must omit the explicit endpoint override."
    assert any(
        "`ListRecords`" in section and "`--url`" in section and "`services[].endpoint`" in section for section in other_sections
    ), "A separate ListRecords example must explain --url and identify services[].endpoint as its source."


def test_imported_graphql_readme_requires_an_explicit_endpoint(tmp_path: Path) -> None:
    """Keep saved profile sign-in out of instructions for an import with no recorded website.

    Args:
        tmp_path: Temporary directory for the API manifest and generated project.
    """
    manifest = tmp_path / "manifest.json"
    write_manifest(graphql_manifest(schema=False), manifest)
    output = tmp_path / "generated"

    generate_from_manifest(manifest, output, "imported-client")

    readme = (output / "README.md").read_text()
    assert "`--url`" in readme, "The imported contract has no recorded site, so its README must explain how to supply --url."
    assert "saved session" not in readme.lower(), "The README must omit saved-session instructions when the manifest contains no recorded sign-in site."
    assert "imported-client login" not in readme, "The imported client README must omit login when the import has no recorded sign-in site."
    assert "python3 -m venv .venv" in readme, "The generated README must show how to create the installation environment."


def test_single_word_capture_command_defaults_to_saved_session(tmp_path: Path) -> None:
    """A matching explicit operation name leaves one saved CLI command and needs no URL.

    Args:
        tmp_path: Temporary directory for the API manifest and generated project.
    """
    import os
    import subprocess
    import sys

    endpoint = "https://records.example.test/graphql"
    discovery = Discovery()
    discovery.add(
        {
            "request": {"url": endpoint, "method": "POST", "postData": {"text": '{"query":"query records { records }","operationName":"records"}'}},
            "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"data":{"records":[]}}'}},
        }
    )
    manifest = tmp_path / "manifest.json"
    report = discovery.files("browser", sign_in_url="https://portal.example.test/dashboard?ticket=transient")
    assert (
        json.loads(report["discovery.json"])["website"] == "https://portal.example.test/dashboard"
    ), "The discovery report must preserve the sign-in URL without its transient query parameter."
    write_manifest(capture_manifest(discovery, report), manifest)
    output = tmp_path / "generated"
    generate_from_manifest(manifest, output, "single-word")
    command = [sys.executable, "-c", "from single_word.public_cli import entrypoint; entrypoint()"]
    environment = {**os.environ, "WEBSITE_CLIENT_PROFILE": str(tmp_path / "absent")}
    help_result = subprocess.run(command + ["--help"], cwd=output, capture_output=True, text=True, env=environment, timeout=15)
    assert help_result.returncode == 0, f"The generated command must show help before login: {help_result.stderr}"
    result = subprocess.run(command + ["records"], cwd=output, capture_output=True, text=True, env=environment, timeout=15)
    assert result.returncode == 1, f"Expected the read without a saved session to exit 1, got {result.returncode}: {result.stderr}"
    assert (
        json.loads(result.stderr)["error"] == "authentication_required"
    ), f"The CLI must tell the caller to authenticate before reading. Error output: {result.stderr}"
