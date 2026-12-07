"""The public producer contract works without discovery-specific structures."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from website_client.browser import BrowserError
from website_client.discovery_manifest import read_bundle, read_text, validate_bundle


def independent_bundle() -> dict[str, Any]:
    """Build a producer example using only the standard library.

    Returns:
        A version 1 manifest dictionary with an empty services list and one
        report document containing forms JSON and its matching SHA-256 digest.
    """
    content = '{"forms": []}'
    producer = {"name": "separate-tool", "version": "1"}
    return {
        "format": "website-client-discovery",
        "version": 1,
        "stage": "discovery",
        "producer": producer,
        "createdAt": "2026-11-01T00:00:00Z",
        "services": [],
        "artifacts": [
            {
                "id": "evidence",
                "name": "forms.json",
                "kind": "report",
                "content": content,
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
                "provenance": {
                    "source": "external",
                    "locations": [],
                    "derivedFrom": [],
                    "producers": [producer],
                },
            }
        ],
    }


def test_independent_producer_document_is_accepted(tmp_path: Path) -> None:
    """A separately serialized producer bundle reads back without changes.

    Args:
        tmp_path: Directory for the manifest written by the independent producer.
    """
    bundle = independent_bundle()
    path = tmp_path / "input.json"
    path.write_text(json.dumps(bundle))

    restored = read_bundle(path)

    assert restored == bundle


def test_tampering_is_detected() -> None:
    """Changing artifact bytes without their hash makes validation fail."""
    bundle = independent_bundle()
    bundle["artifacts"][0]["content"] = "changed"

    with pytest.raises(BrowserError, match="hash"):
        validate_bundle(bundle)


def test_duplicate_json_keys_are_rejected(tmp_path: Path) -> None:
    """A duplicate JSON key prevents loading even when the last value is valid.

    Args:
        tmp_path: Directory for the valid manifest and its duplicate-key variant.
    """
    valid_manifest = independent_bundle()
    valid_json = json.dumps(valid_manifest)
    valid_path = tmp_path / "manifest.json"
    valid_path.write_text(valid_json)
    duplicate_key_path = tmp_path / "duplicate.json"
    duplicate_key_path.write_text('{"version":0,' + valid_json[1:])

    assert read_bundle(valid_path) == valid_manifest
    with pytest.raises(BrowserError, match="valid JSON discovery bundle"):
        read_bundle(duplicate_key_path)


def test_read_limit_counts_bytes(tmp_path: Path) -> None:
    """Ten two-byte characters exceed the 15-byte read limit and raise a size error.

    Args:
        tmp_path: Directory for the UTF-8 input file.
    """
    path = tmp_path / "large.json"
    path.write_bytes("é".encode() * 10)

    with pytest.raises(BrowserError, match="size limit"):
        read_text(path, limit=15)
