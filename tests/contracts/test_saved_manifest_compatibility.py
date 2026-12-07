"""Check that a manifest saved by an older generator keeps its canonical bytes."""

import json
from pathlib import Path

from website_client.discovery_manifest import read_manifest, write_manifest


def test_saved_manifest_and_equivalent_json_keep_the_same_canonical_bytes(tmp_path: Path) -> None:
    """Read a saved v1 manifest and equivalent JSON, then write identical canonical bytes.

    Args:
        tmp_path: Pytest directory for the equivalent input and both output files.
    """
    saved = Path(__file__).resolve().parents[1] / "fixtures/saved-discovery-manifest-v1.json"
    expected_bytes = saved.read_bytes()
    decoded = json.loads(expected_bytes)
    reversed_keys = dict(reversed(decoded.items()))
    equivalent = tmp_path / "equivalent.json"
    equivalent.write_text(json.dumps(reversed_keys, ensure_ascii=True, separators=(",", ":")), encoding="utf-8")

    restored = read_manifest(saved)
    restored_equivalent = read_manifest(equivalent)
    saved_output = tmp_path / "saved-output.json"
    equivalent_output = tmp_path / "equivalent-output.json"
    write_manifest(restored, saved_output)
    write_manifest(restored_equivalent, equivalent_output)

    assert equivalent.read_bytes() != expected_bytes, "The equivalent input must differ in JSON key order, spacing and Unicode escapes"
    assert restored_equivalent == restored, "Equivalent JSON must restore the same manifest record, including source manifests"
    assert saved_output.read_bytes() == expected_bytes, "The older v1 manifest must retain its original canonical bytes"
    assert equivalent_output.read_bytes() == expected_bytes, "Equivalent JSON must serialize to the saved v1 canonical bytes"
