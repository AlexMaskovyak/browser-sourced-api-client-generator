"""Document installed GraphQL command names and which callers supply an endpoint."""

import json
import re

from tests.support.api_bundles import graphql_bundle
from website_client.bundle_capture import capture_bundle
from website_client.discovery import Discovery
from website_client.discovery_manifest import write_bundle
from website_client.pipeline import generate_bundle


def test_captured_graphql_readme_starts_with_saved_session(tmp_path):
    """Lead with installed saved-session reads and explain explicit endpoint commands separately."""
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
    write_bundle(capture_bundle(discovery, discovery.files("browser", sign_in_url=website)), manifest)
    output = tmp_path / "generated"

    generate_bundle(manifest, output, "records-client")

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


def test_imported_graphql_readme_requires_an_explicit_endpoint(tmp_path):
    """Keep saved profile sign-in out of instructions for an import with no recorded website."""
    manifest = tmp_path / "manifest.json"
    write_bundle(graphql_bundle(schema=False), manifest)
    output = tmp_path / "generated"

    generate_bundle(manifest, output, "imported-client")

    readme = (output / "README.md").read_text()
    assert "`--url`" in readme
    assert "saved session" not in readme.lower()
    assert "imported-client login" not in readme
