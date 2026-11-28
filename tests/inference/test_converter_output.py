"""Validate external converter output before it enters the generation pipeline."""

import json

import pytest

from website_client import har_inference
from website_client.browser import BrowserError


def test_converter_result_size_limit_is_inclusive(tmp_path, monkeypatch):
    """Converter JSON at the byte limit is accepted and one extra byte is rejected."""
    result_path = tmp_path / "result.json"
    contract = {"openapi": {}, "warnings": [], "leaks": []}
    encoded = json.dumps(contract).encode()
    monkeypatch.setattr(har_inference, "MAX_CONVERTER_RESULT_BYTES", len(encoded))

    result_path.write_bytes(encoded)

    assert har_inference._read_converter_result(result_path) == contract

    # One trailing space keeps the JSON valid and changes only its byte count.
    result_path.write_bytes(encoded + b" ")

    with pytest.raises(BrowserError, match="har_inference_failed"):
        har_inference._read_converter_result(result_path)


def test_converter_result_requires_structured_diagnostics(tmp_path):
    """Converter output with string diagnostics is rejected as an invalid result."""
    result_path = tmp_path / "result.json"
    result_path.write_text(
        json.dumps({"openapi": {}, "warnings": "invalid", "leaks": []})
    )

    with pytest.raises(BrowserError, match="har_inference_invalid_result"):
        har_inference._read_converter_result(result_path)
