"""Check the privacy boundary independently of local generation readiness."""

import json
from dataclasses import replace

import pytest

from website_client.discovery_manifest import encoded
from website_client.discovery_manifest.records import Artifact, Manifest, Service, Status
from website_client.export_review import review_export
from website_client.normalization import normalize_manifest


@pytest.mark.parametrize("location", ["original", "normalized", "note", "source", "producer"])
def test_ready_service_still_requires_review_of_original_and_derived_documents(location: str) -> None:
    """Preserve a public password field declaration but withhold an unknown value.

    Args:
        location: Single document or metadata field that differs from the public control.
    """
    public = _api_candidate("List items")
    private = _change_one_location(public, location)
    vocabulary = frozenset(
        {
            *public.normalization.notes,
            public.source_manifests[0].sha256,
            "inventory.json",
            "normalized-openapi.json",
            "https://inventory.test/",
            "openapi",
            "3.1.0",
            "info",
            "title",
            "Inventory",
            "version",
            "1",
            "paths",
            "/items",
            "get",
            "responses",
            "200",
            "description",
            "List items",
            "components",
            "schemas",
            "Login",
            "type",
            "object",
            "properties",
            "password",
            "string",
        }
    )
    for manifest in (public, private):
        assert manifest.services[0].status is Status.READY, "Both definitions must permit local generation"
        assert len(manifest.artifacts) == 2, "Review must include both original and normalized documents"

    approved = review_export("manifest.json", encoded(public.to_dict()).encode(), public_text=vocabulary)
    withheld = review_export("manifest.json", encoded(private.to_dict()).encode(), public_text=vocabulary)

    assert approved.approved, "Public documentation and field declarations should survive review"
    assert not withheld.approved, "Generation readiness bypassed the privacy review"


def _api_candidate(description: str) -> Manifest:
    """Return a ready normalized service with its original documents and source metadata.

    Args:
        description: Response documentation in the supplied definition.
    """
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "paths": {"/items": {"get": {"responses": {"200": {"description": description}}}}},
        "components": {"schemas": {"Login": {"type": "object", "properties": {"password": {"type": "string"}}}}},
    }
    artifact = Artifact.create("inventory.json", "openapi", json.dumps(definition), "external")
    service = Service.create("openapi", "https://inventory.test/", artifact.id)
    return normalize_manifest(Manifest.create((artifact,), (service,)))


def _change_one_location(public: Manifest, location: str) -> Manifest:
    """Return one changed candidate with valid IDs, hashes and references.

    Args:
        public: Normalized control from a trusted synthetic definition.
        location: Original or derived document, normalization note, producer or source digest.
    """
    if location == "note":
        return replace(public, normalization=replace(public.normalization, notes=("Cypress",)))
    if location == "source":
        return replace(public, source_manifests=(replace(public.source_manifests[0], sha256="a" * 64),))
    if location == "producer":
        return replace(public, producer=replace(public.producer, name="Birch"))

    original, normalized = public.artifacts
    service = public.services[0]
    if location == "original":
        original = Artifact.create(original.name, original.kind, original.content.replace("List items", "Orchard membership"), "external")
        normalized = replace(normalized, provenance=replace(normalized.provenance, derived_from=(original.id,)))
        service = replace(service, source_schema_artifact=original.id)
    else:
        content = normalized.content.replace("List items", "River membership")
        normalized = Artifact.create(normalized.name, normalized.kind, content, "normalized", derived_from=(original.id,))
        service = replace(service, schema_artifact=normalized.id)
    return replace(public, artifacts=(original, normalized), services=(service,))


@pytest.mark.parametrize(
    ("kind", "document"),
    [
        pytest.param("report", '{"summary":{"items":["Juniper"]}}', id="nested-report"),
        pytest.param("report", '{"summary":{"Maple":"Public"}}', id="nested-key"),
        pytest.param("report", '{"example":"Public"}', id="sample-even-if-public-word"),
        pytest.param("report", '{"password":"Public"}', id="credential-even-if-public-word"),
        pytest.param("report", '{"summary":{"log":{"entries":[{"request":{"url":"Public"}}]}}}', id="nested-traffic"),
        pytest.param("report", '{"exchanges":[{}]}', id="mislabeled-exchanges"),
        pytest.param("report", '{"summary":12345}', id="account-number"),
        pytest.param("report", '{"summary":"Cedar","summary":"Public"}', id="duplicate-key"),
        pytest.param("report", "not JSON", id="unsupported-report"),
        pytest.param("graphql-operations", "query List { items }", id="unsupported-document"),
        pytest.param("har", '{"log":{"entries":[{"request":{"url":"https://elm.test/"}}]}}', id="traffic"),
        pytest.param("har", '{"log":{"entries":[{"request":{"url":"Public"}}]}}', id="traffic-public-words"),
        pytest.param("har", '{"log":{"entries":[],"summary":"Ash"}}', id="traffic-metadata"),
    ],
)
def test_unresolved_attachment_stays_private(kind: str, document: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Withhold unresolved attachments and disclose no private input in diagnostics.

    Args:
        kind: Manifest attachment category.
        document: Independently seeded attachment content.
        capsys: Captured standard output and error streams.
    """
    artifact = Artifact.create("data.json", kind, document, "report")
    candidate = encoded(Manifest.create((artifact,)).to_dict()).encode()
    vocabulary = frozenset({"data.json", "summary", "items", "Public", "password", "example", "log", "entries", "request", "url", "exchanges"})

    result = review_export("manifest.json", candidate, public_text=vocabulary)

    assert not result.approved, "An unresolved attachment passed review"
    assert result.finding in {"Private or unresolved export content.", "Invalid or unsupported export content."}, "Unexpected review diagnostic"
    assert capsys.readouterr() == ("", ""), "Review wrote candidate diagnostics to a stream"


def test_review_covers_provenance_and_rejects_unknown_evidence() -> None:
    """Require public source references and fail closed on unrecognized evidence fields."""
    location = "https://inventory.test/"
    vocabulary = frozenset({"data.har", "log", "entries", location})
    artifact = Artifact.create("data.har", "har", '{"log":{"entries":[]}}', "report", locations=(location,))
    data = Manifest.create((artifact,)).to_dict()
    provenance = data["artifacts"][0]["provenance"]
    control = review_export("manifest.json", encoded(data).encode(), public_text=vocabulary)

    provenance["locations"] = ["https://inventory.test/private-record"]
    unknown_source = review_export("manifest.json", encoded(data).encode(), public_text=vocabulary)
    provenance["locations"] = [location]
    provenance["evidence"] = [{"note": "Willow"}]
    unknown_evidence = review_export("manifest.json", encoded(data).encode(), public_text=vocabulary)

    assert control.approved, "An empty archive with a public source should pass review"
    assert not unknown_source.approved, "A private source reference passed review"
    assert not unknown_evidence.approved, "Unknown evidence bypassed review"


@pytest.mark.parametrize("content", [b"\xff", b"[]", b'{"version":1,"version":1}', b"{}"], ids=["utf8", "array", "duplicate", "incomplete"])
def test_malformed_candidate_has_no_approval(content: bytes) -> None:
    """Reject malformed bytes without exposing parser messages.

    Args:
        content: Invalid UTF-8, JSON or manifest bytes.
    """
    result = review_export("manifest.json", content)

    assert not result.matches("manifest.json", content), "Invalid data matched an approval"
    assert result.finding == "Invalid or unsupported export content.", "Expected a fixed parser diagnostic"


def test_extension_cannot_disguise_credentials_as_field_declarations() -> None:
    """Withhold a populated password hidden under a public extension name."""
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1", "x-extra": {"properties": {"password": "string"}}},
        "paths": {},
    }
    artifact = Artifact.create("api.json", "openapi", json.dumps(definition), "external")
    candidate = encoded(Manifest.create((artifact,)).to_dict()).encode()
    vocabulary = frozenset(
        {"api.json", "openapi", "3.1.0", "info", "title", "Inventory", "version", "1", "x-extra", "properties", "password", "string", "paths"}
    )

    review = review_export("manifest.json", candidate, public_text=vocabulary)

    assert not review.approved, "An extension passed a credential off as a field declaration"


def test_timestamp_cannot_carry_an_arbitrary_digit_sequence() -> None:
    """Withhold account-length fractional seconds even in schema-valid metadata."""
    artifact = Artifact.create("report.json", "report", "{}", "report")
    manifest = Manifest.create((artifact,), created_at="2026-01-01T00:00:00.1234567890123456Z")
    candidate = encoded(manifest.to_dict()).encode()

    review = review_export("manifest.json", candidate, public_text=frozenset({"report.json"}))

    assert not review.approved, "Unbounded timestamp precision bypassed metadata review"


@pytest.mark.parametrize("field", ["session_token", "access_token", "Set-Cookie", "apiKey", "sample", "sessionId", "client_secret", "firstName", "accountId"])
@pytest.mark.parametrize("kind", ["report", "har"])
def test_trusted_words_cannot_authorize_private_record_values(kind: str, field: str) -> None:
    """Withhold a private record even if its field name and value are public elsewhere.

    Args:
        kind: JSON report or HTTP archive containing the record.
        field: Credential, sample or account field in the synthetic record.
    """
    # Both inputs use the same public words. Only the role of the value changes.
    vocabulary = frozenset({"data.json", "summary", "Public", "log", "entries", field})
    public_record = {"summary": "Public"}
    private_record = {field: "Public"}
    if kind == "har":
        public_record = {"log": {"entries": [], **public_record}}
        private_record = {"log": {"entries": [], **private_record}}

    # Rebuild each document so its checksum cannot cause the refusal.
    public_file = Artifact.create("data.json", kind, json.dumps(public_record), "report")
    private_file = Artifact.create("data.json", kind, json.dumps(private_record), "report")
    public_bytes = encoded(Manifest.create((public_file,)).to_dict()).encode()
    private_bytes = encoded(Manifest.create((private_file,)).to_dict()).encode()

    # Compare decisions without including either record in a failure message.
    control = review_export("manifest.json", public_bytes, public_text=vocabulary)
    result = review_export("manifest.json", private_bytes, public_text=vocabulary)

    assert control.approved, "Public documentation should be eligible for review"
    assert not result.approved, "A trusted word authorized a private record value"


def test_openapi_properties_without_explicit_object_type_keep_public_wire_names() -> None:
    """Approve a field declaration without treating the password field name as a sample."""
    # OpenAPI permits properties without an explicit object type.
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "paths": {},
        "components": {"schemas": {"Login": {"properties": {"password": {"type": "string"}}}}},
    }
    vocabulary = frozenset(
        {
            "api.json",
            "openapi",
            "3.1.0",
            "info",
            "title",
            "Inventory",
            "version",
            "1",
            "paths",
            "components",
            "schemas",
            "Login",
            "properties",
            "password",
            "type",
            "string",
        }
    )
    artifact = Artifact.create("api.json", "openapi", json.dumps(definition), "external")
    candidate = encoded(Manifest.create((artifact,)).to_dict()).encode()

    # Review the same wire format used for definitions that declare an object type.
    decision = review_export("manifest.json", candidate, public_text=vocabulary)

    assert decision.approved, "Omitting the optional object type hid a public field declaration"


@pytest.mark.parametrize("location", ["property", "parameter", "reference"])
def test_credential_declaration_cannot_publish_a_literal_pattern(location: str) -> None:
    """Withhold a credential pattern even when each word is trusted independently.

    Args:
        location: Inline field, header parameter or referenced component schema.
    """
    # Treat the literal as trusted to isolate the policy for patterns.
    vocabulary = frozenset(
        {
            "api.json",
            "openapi",
            "3.1.0",
            "info",
            "title",
            "Inventory",
            "version",
            "1",
            "paths",
            "components",
            "schemas",
            "Login",
            "properties",
            "session_token",
            "type",
            "string",
            "pattern",
            "^opaque-42Px$",
            "parameters",
            "Token",
            "name",
            "in",
            "header",
            "schema",
            "$ref",
            "#/components/schemas/Token",
        }
    )
    public_bytes = _credential_definition(location, include_pattern=False)
    private_bytes = _credential_definition(location, include_pattern=True)

    # Both definitions carry the same wire name and differ only in the pattern.
    control = review_export("manifest.json", public_bytes, public_text=vocabulary)
    result = review_export("manifest.json", private_bytes, public_text=vocabulary)

    assert control.approved, "A credential field declaration without a value should pass"
    assert not result.approved, "A literal credential pattern passed as public documentation"


def _credential_definition(location: str, *, include_pattern: bool) -> bytes:
    """Return UTF-8 manifest bytes for a generated OpenAPI credential declaration.

    Args:
        location: Inline property, parameter or reference to a reusable schema.
        include_pattern: Whether to include the synthetic value constraint.
    """
    # Keep the schema identical across inline and referenced declarations.
    schema = {"type": "string"}
    if include_pattern:
        schema["pattern"] = "^opaque-42Px$"
    components = {"schemas": {"Login": {"properties": {"session_token": schema}}}}
    if location == "reference":
        components["schemas"]["Token"] = schema
        components["schemas"]["Login"]["properties"]["session_token"] = {"$ref": "#/components/schemas/Token"}
    if location == "parameter":
        parameter = {"name": "session_token", "in": "header", "schema": schema}
        components = {"parameters": {"Token": parameter}}

    # Generate valid file references and checksums for each independent candidate.
    definition = {"openapi": "3.1.0", "info": {"title": "Inventory", "version": "1"}, "paths": {}, "components": components}
    artifact = Artifact.create("api.json", "openapi", json.dumps(definition), "external")
    manifest = Manifest.create((artifact,))
    return encoded(manifest.to_dict()).encode()
