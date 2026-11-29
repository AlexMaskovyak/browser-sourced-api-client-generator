"""Validate portable observed GraphQL standard body-field contracts."""

import json

import pytest

from website_client.browser import BrowserError
from website_client.discovery_manifest import artifact, new_bundle
from website_client.discovery_manifest.records import Manifest
from website_client.operation_generation import shell_configuration
from website_client.operation_requests import RequestStyle, request_styles
from website_client.operation_runtime import DEFAULT_POST_FIELDS


def observed_manifest(metadata, *, report_metadata=None, request_metadata=None):
    """Construct a validated report at the ordinary request-style input boundary."""
    endpoint = {"origin": "https://example.test", "path": "/graphql", "method": "POST", "graphql": {"name": "Find", **metadata}, **(request_metadata or {})}
    report = {"endpoints": [endpoint], **(report_metadata or {})}
    return Manifest.from_dict(new_bundle([artifact("discovery.json", "report", json.dumps(report), "report")], []))


def test_legacy_request_style_uses_established_standard_fields():
    """Reports without the new field list retain the established three-field envelope."""
    styles = request_styles(observed_manifest({}), "https://example.test/graphql")

    assert styles["Find"].post_fields == DEFAULT_POST_FIELDS
    assert RequestStyle().post_fields == DEFAULT_POST_FIELDS


@pytest.mark.parametrize("fields", [[], ["variables"], ["query", "query"], ["query", "role"], ["query", {}], "query", None])
def test_malformed_or_private_request_field_evidence_is_rejected(fields):
    """Malformed lists and extra field names fail at interpretation before generation or transport."""
    manifest = observed_manifest({"postFields": fields})

    with pytest.raises(BrowserError):
        request_styles(manifest, "https://example.test/graphql")


@pytest.mark.parametrize(
    "path,parameters,login_start,command_conflict,expected_start",
    [
        ("/graphql", ["operationName"], "https://example.test/sign-in", False, "https://example.test/sign-in"),
        ("/graphql", [], None, False, "https://example.test/dashboard"),
        ("/graphql", [], "https://example.test/sign-in?private=value", False, "https://example.test/dashboard"),
        ("/graphql", ["operationName", "tenant"], None, False, None),
        ("/records/{id_1}", [], None, False, None),
        ("/graphql", [], None, True, None),
    ],
)
def test_shell_requires_a_reproducible_url_and_an_available_command(path, parameters, login_start, command_conflict, expected_start):
    """Preserve the one-shot read while packaging only safe, reproducible flagless shell requests."""
    landing = "https://example.test/dashboard"
    view = "https://example.test/records"
    endpoint = "https://example.test" + path
    report = {"source": "browser", "loginLanding": landing, "loginStart": login_start}
    request = {"path": path, "applicationPages": [view], "queryParameters": parameters}
    styles = request_styles(observed_manifest({}, report_metadata=report, request_metadata=request), endpoint)
    operation = {"browserReadPages": list(styles["Find"].browser_pages)}
    operations = {"Find": operation}
    if command_conflict:
        operations["shell"] = {"write": True}

    actual = shell_configuration(operations, styles, endpoint)

    assert styles["Find"].browser_pages == (landing, view)
    expected = {"endpoint": endpoint, "loginStart": expected_start, "operations": ["Find"]} if expected_start else None
    assert actual == expected
