"""Validate portable observed GraphQL standard body-field contracts."""

import json

import pytest

from website_client.browser import BrowserError
from website_client.discovery_manifest import artifact, new_bundle
from website_client.discovery_manifest.records import Manifest
from website_client.operation_requests import RequestStyle, request_styles
from website_client.operation_runtime import DEFAULT_POST_FIELDS


def observed_manifest(metadata):
    """Construct a validated report at the ordinary request-style input boundary."""
    report = {"endpoints": [{"origin": "https://example.test", "path": "/graphql", "method": "POST", "graphql": {"name": "Find", **metadata}}]}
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
