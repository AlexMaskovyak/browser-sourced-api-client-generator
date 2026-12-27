"""Keep unverified exchanges and unresolved URL evidence private across manifest revisions."""

import json

import pytest

from website_client.discovery_manifest import encoded, sha256
from website_client.discovery_manifest.records import Artifact, Manifest, Service
from website_client.export_review import review_export


@pytest.mark.parametrize("change", ["exchange-id", "missing-har", "wrong-kind", "unverified-link", "private-id", "private-reference"])
def test_service_exchange_cannot_authorize_unverified_evidence(change: str) -> None:
    """Withhold an exchange even if its source is a real archive with no matching entry.

    Args:
        change: Substituted or private ID, missing or private source, wrong file kind
            or a reference to an archive without a matching exchange.
    """
    # Save the control before adding any exchange to the same service.
    archive = Artifact.create("data.har", "har", '{"log":{"entries":[]}}', "report")
    report = Artifact.create("discovery.json", "report", "{}", "report")
    endpoint = "https://inventory.test/"
    service = Service.create("openapi", endpoint)
    data = Manifest.create((archive, report), (service,)).to_dict()
    vocabulary = frozenset({"data.har", "discovery.json", "log", "entries", endpoint})
    control_bytes = encoded(data).encode()

    # Legacy readers reject the field. Readers supporting exchanges must reject the unverified link.
    identities = {"exchange-id": sha256("substituted"), "private-id": "Olive"}
    references = {"missing-har": "artifact-" + sha256("missing"), "wrong-kind": report.id, "private-reference": "Spruce"}
    exchange_id = identities.get(change, sha256("observed"))
    source_id = references.get(change, archive.id)
    data["services"][0]["exchanges"] = [{"id": exchange_id, "sourceArtifacts": [source_id]}]
    candidate_bytes = encoded(data).encode()

    # Review both serializations with identical permissions.
    control = review_export("manifest.json", control_bytes, public_text=vocabulary)
    result = review_export("manifest.json", candidate_bytes, public_text=vocabulary)

    assert control.approved, "The legacy candidate without an exchange must pass the same review"
    assert not result.approved, f"Review accepted an unverified service exchange ({change})"


@pytest.mark.parametrize("identity", [sha256("observed"), sha256("substituted"), "Hazel"], ids=["digest", "substituted-digest", "private-text"])
def test_har_entry_identity_is_not_proof_of_privacy(identity: str) -> None:
    """Withhold raw exchanges even if every word in the entry is public.

    Args:
        identity: Synthetic observed, substituted or private exchange ID.
    """
    # Public digests isolate the traffic rule from unknown vocabulary.
    entry = {"_exchangeId": identity}
    content = json.dumps({"log": {"entries": [entry]}})
    archive = Artifact.create("data.har", "har", content, "report")
    manifest = Manifest.create((archive,))
    candidate = encoded(manifest.to_dict()).encode()
    vocabulary = frozenset({"data.har", "log", "entries", "_exchangeId", sha256("observed"), sha256("substituted")})

    # A digest alone cannot authorize the exchange it describes.
    result = review_export("manifest.json", candidate, public_text=vocabulary)

    assert not result.approved, "An unverified traffic record received approval"


@pytest.mark.parametrize("field", ["source", "offset", "pattern", "unresolved", "empty-record"])
def test_unresolved_url_is_private_even_when_its_words_are_public(field: str) -> None:
    """Reject unresolved source evidence and changes to any of its members.

    Args:
        field: Private member, unmodified unresolved record or empty record without numeric samples.
    """
    # An empty record isolates the presence of unresolved evidence from its contents.
    record = {"source": "app.js", "offset": 0, "pattern": "/items"}
    changes = {"source": "Linden", "offset": 12345678, "pattern": "/Alder"}
    if field in changes:
        record[field] = changes[field]
    if field == "empty-record":
        record = {}

    # Regenerate both checksums before checking the list with and without a record.
    vocabulary = frozenset({"discovery.json", "unresolvedUrls", "source", "app.js", "offset", "pattern", "/items"})
    control_bytes = _report_bytes([])
    candidate_bytes = _report_bytes([record])

    control = review_export("manifest.json", control_bytes, public_text=vocabulary)
    result = review_export("manifest.json", candidate_bytes, public_text=vocabulary)

    assert control.approved, "An empty unresolved URL list should be eligible for review"
    assert not result.approved, f"Review accepted an unresolved URL ({field})"


def _report_bytes(records: list[dict[str, str | int]]) -> bytes:
    """Return a UTF-8 discovery manifest containing the supplied unresolved URL records.

    Args:
        records: Source names, offsets and patterns. An empty list represents no unresolved URLs.
    """
    content = json.dumps({"unresolvedUrls": records})
    report = Artifact.create("discovery.json", "report", content, "report")
    manifest = Manifest.create((report,))
    return encoded(manifest.to_dict()).encode()
