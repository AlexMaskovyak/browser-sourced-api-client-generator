"""Keep unverified exchanges and unresolved URL evidence private across manifest revisions."""

import json

import pytest

from website_client.discovery_manifest import encoded
from website_client.discovery_manifest.records import Artifact, Manifest, Service
from website_client.export_review import review_export


@pytest.mark.parametrize("change", ["exchange-id", "missing-har", "wrong-kind", "unverified-link", "private-id", "private-reference"])
def test_service_exchange_cannot_authorize_unverified_evidence(change: str) -> None:
    """Withhold an exchange even if its source is a real archive with no matching entry.

    Args:
        change: Tampered ID, absent source, wrong artifact kind or unverified association.
    """
    archive = Artifact.create("data.har", "har", '{"log":{"entries":[]}}', "report")
    report = Artifact.create("discovery.json", "report", "{}", "report")
    endpoint = "https://inventory.test/"
    service = Service.create("openapi", endpoint)
    data = Manifest.create((archive, report), (service,)).to_dict()
    vocabulary = frozenset({"data.har", "discovery.json", "log", "entries", endpoint})
    control = review_export("manifest.json", encoded(data).encode(), public_text=vocabulary)

    identities = {"exchange-id": "b" * 64, "private-id": "Olive"}
    references = {"missing-har": "artifact-" + "c" * 64, "wrong-kind": report.id, "private-reference": "Spruce"}
    data["services"][0]["exchanges"] = [{"id": identities.get(change, "a" * 64), "sourceArtifacts": [references.get(change, archive.id)]}]
    result = review_export("manifest.json", encoded(data).encode(), public_text=vocabulary)

    assert control.approved, "The legacy candidate without an exchange must pass the same review"
    assert not result.approved, "Unverified exchange evidence passed review"


@pytest.mark.parametrize("identity", ["a" * 64, "d" * 64, "Hazel"], ids=["digest", "substituted-digest", "private-text"])
def test_har_entry_identity_is_not_proof_of_privacy(identity: str) -> None:
    """Withhold raw exchanges even if every word in the entry is public.

    Args:
        identity: Synthetic observed, substituted or private exchange ID.
    """
    content = json.dumps({"log": {"entries": [{"_exchangeId": identity}]}})
    archive = Artifact.create("data.har", "har", content, "report")
    candidate = encoded(Manifest.create((archive,)).to_dict()).encode()
    vocabulary = frozenset({"data.har", "log", "entries", "_exchangeId", "a" * 64, "d" * 64})

    result = review_export("manifest.json", candidate, public_text=vocabulary)

    assert not result.approved, "An unverified traffic record received approval"


@pytest.mark.parametrize("field", ["source", "offset", "pattern", "unresolved"])
def test_unresolved_url_is_private_even_when_its_words_are_public(field: str) -> None:
    """Reject unresolved source evidence and changes to any of its members.

    Args:
        field: Location of the private sample or the unmodified unresolved control.
    """
    record = {"source": "app.js", "offset": 0, "pattern": "/items"}
    changes = {"source": "Linden", "offset": 12345678, "pattern": "/Alder"}
    if field in changes:
        record[field] = changes[field]
    vocabulary = frozenset({"discovery.json", "unresolvedUrls", "source", "app.js", "offset", "pattern", "/items"})
    empty = Artifact.create("discovery.json", "report", '{"unresolvedUrls":[]}', "report")
    populated = Artifact.create("discovery.json", "report", json.dumps({"unresolvedUrls": [record]}), "report")

    control = review_export("manifest.json", encoded(Manifest.create((empty,)).to_dict()).encode(), public_text=vocabulary)
    result = review_export("manifest.json", encoded(Manifest.create((populated,)).to_dict()).encode(), public_text=vocabulary)

    assert control.approved, "An empty unresolved URL list should be eligible for review"
    assert not result.approved, "An unresolved URL record passed export review"
