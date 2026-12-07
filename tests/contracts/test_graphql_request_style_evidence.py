"""Validate portable observed GraphQL standard body-field contracts."""

import json
from collections.abc import Mapping

import pytest

from website_client.browser import BrowserError
from website_client.discovery_manifest.records import Artifact, Manifest
from website_client.operation_requests import RequestStyle, request_styles
from website_client.operation_runtime import DEFAULT_POST_FIELDS


def observed_manifest(metadata: Mapping[str, object]) -> Manifest:
    """Build the discovery manifest used to test GraphQL request-style evidence.

    Args:
        metadata: GraphQL observation fields to include in the synthetic report.

    Returns:
        A discovery-stage Manifest with one report document and no service records.
    """
    report = {"endpoints": [{"origin": "https://example.test", "path": "/graphql", "method": "POST", "graphql": {"name": "Find", **metadata}}]}
    document = Artifact.create("discovery.json", "report", json.dumps(report), "report")
    return Manifest.create((document,))


def test_legacy_request_style_uses_established_standard_fields(*, default_post_fields: tuple[str, ...] = DEFAULT_POST_FIELDS) -> None:
    """Reports without the new field list retain the established three-field envelope.

    Args:
        default_post_fields: Standard body fields expected when a capture predates field observations.
    """
    styles = request_styles(observed_manifest({}), "https://example.test/graphql")

    assert styles["Find"].post_fields == default_post_fields, "An older capture must use the standard POST field order."
    assert RequestStyle().post_fields == default_post_fields, "A default request style must use the standard POST fields."


@pytest.mark.parametrize("fields", [[], ["variables"], ["query", "query"], ["query", "role"], ["query", {}], "query", None])
def test_malformed_or_private_request_field_evidence_is_rejected(fields: object) -> None:
    """Malformed lists and extra field names fail at interpretation before generation or transport.

    Args:
        fields: Invalid field observation to reject at the request-style boundary.
    """
    manifest = observed_manifest({"postFields": fields})

    with pytest.raises(BrowserError, match="POST field"):
        request_styles(manifest, "https://example.test/graphql")
