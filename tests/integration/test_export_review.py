"""Check export approval for an unassigned report in a discovery manifest."""

import json

import pytest

from website_client.discovery_manifest.records import Artifact, Kind, Manifest, Source
from website_client.export_review import review_export

PUBLIC_TEXT = frozenset({"summary", "Public documentation", "report.json"})


def test_approval_matches_only_the_reviewed_filename_and_bytes(
    *,
    public_text: frozenset[str] = PUBLIC_TEXT,
) -> None:
    """Approve the public report and invalidate approval after any rename or edit.

    Args:
        public_text: Trusted report names, keys and values.
    """
    candidate = _manifest_bytes("report.json", "Public documentation")
    edited = _manifest_bytes("report.json", "The orchard opens in spring")

    review = review_export("manifest.json", candidate, public_text=public_text)

    assert review.approved, "The public report should pass export review"
    assert review.matches("manifest.json", candidate), "Approval should cover the original export"
    assert not review.matches("renamed.json", candidate), "Approval survived a filename change"
    assert not review.matches("manifest.json", candidate + b"\n"), "Approval survived a whitespace edit"
    assert not review.matches("manifest.json", edited), "Approval survived a report edit"


@pytest.mark.parametrize(
    ("name", "summary"),
    [
        pytest.param("report.json", "The orchard opens in spring", id="unreviewed-description"),
        pytest.param("orchard.json", "Public documentation", id="unreviewed-filename"),
    ],
)
def test_export_withholds_unreviewed_report_text_even_with_valid_hashes(
    name: str,
    summary: str,
    *,
    public_text: frozenset[str] = PUBLIC_TEXT,
) -> None:
    """Withhold a valid manifest when one report field falls outside the public vocabulary.

    Args:
        name: Embedded report filename.
        summary: Description stored in the report.
        public_text: Trusted report names, keys and values.
    """
    candidate = _manifest_bytes(name, summary)

    review = review_export("manifest.json", candidate, public_text=public_text)

    assert not review.approved, "Export review accepted unreviewed report text"
    assert not review.matches("manifest.json", candidate), "A withheld export matched as approved"


def _manifest_bytes(name: str, summary: str) -> bytes:
    """Build a discovery manifest with fresh report identifiers and hashes.

    Args:
        name: Embedded report filename.
        summary: Description stored in the report.

    Returns:
        UTF-8 manifest bytes with one unassigned JSON report.
    """
    report = Artifact.create(name, Kind.REPORT, json.dumps({"summary": summary}), Source.REPORT)
    manifest = Manifest.create((report,), created_at="2026-01-01T00:00:00Z")
    return json.dumps(manifest.to_dict()).encode("utf-8")
