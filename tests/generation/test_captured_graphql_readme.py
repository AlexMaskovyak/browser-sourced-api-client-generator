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
    _, first_workflow, *other_sections = re.split(r"(?m)(?=^## )", readme)
    assert "saved session" in first_workflow.splitlines()[0].lower(), first_workflow
    assert "recorded" in first_workflow.lower() and "endpoint" in first_workflow.lower()
    assert re.search(r"(?m)^records-client login\s*$", first_workflow)
    assert re.search(r"(?m)^records-client list-records\s*$", first_workflow)
    assert "from records_client import Client" in first_workflow
    assert "Client().list_records()" in first_workflow
    assert "--url" not in first_workflow
    assert any("`ListRecords`" in section and "`--url`" in section and "`services[].endpoint`" in section for section in other_sections)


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
    assert "`--url`" in readme
    assert "saved session" not in readme.lower()
    assert "imported-client login" not in readme
    assert "python3 -m venv .venv" in readme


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
    assert json.loads(report["discovery.json"])["website"] == "https://portal.example.test/dashboard"
    write_manifest(capture_manifest(discovery, report), manifest)
    output = tmp_path / "generated"
    generate_from_manifest(manifest, output, "single-word")
    command = [sys.executable, "-c", "from single_word.public_cli import entrypoint; entrypoint()"]
    environment = {**os.environ, "WEBSITE_CLIENT_PROFILE": str(tmp_path / "absent")}
    help_result = subprocess.run(command + ["--help"], cwd=output, capture_output=True, text=True, env=environment, timeout=15)
    assert help_result.returncode == 0, help_result.stderr
    result = subprocess.run(command + ["records"], cwd=output, capture_output=True, text=True, env=environment, timeout=15)
    assert result.returncode == 1
    assert json.loads(result.stderr)["error"] == "authentication_required"
