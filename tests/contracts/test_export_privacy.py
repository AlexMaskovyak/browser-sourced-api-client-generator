"""Check the privacy boundary independently of local generation readiness."""

import json
from dataclasses import replace

import pytest

from website_client.definitions import openapi_document
from website_client.discovery_manifest import encoded, sha256
from website_client.discovery_manifest.records import Artifact, Manifest, Service, Status
from website_client.export_review import review_export
from website_client.normalization import normalize_manifest


@pytest.mark.parametrize("location", ["original", "normalized", "note", "source", "producer"])
def test_ready_service_still_requires_review_of_original_and_derived_documents(location: str) -> None:
    """Preserve a public password field declaration but withhold an unknown value.

    Args:
        location: Single document or metadata field that differs from the public control.
    """
    # Establish permissions independently of either candidate.
    vocabulary = _inventory_vocabulary()
    public = _api_candidate("List items")
    private = _change_one_location(public, location)
    public_bytes = _manifest_bytes(public)
    private_bytes = _manifest_bytes(private)

    # Compare the same generation-ready service with one private field changed.
    control = review_export("manifest.json", public_bytes, public_text=vocabulary)
    result = review_export("manifest.json", private_bytes, public_text=vocabulary)

    # Confirm that both fixtures reached the intended generation stage.
    for manifest in (public, private):
        generation_ready = manifest.services[0].status is Status.READY
        document_names = {item.name for item in manifest.artifacts}
        expected_documents = {"inventory.json", "normalized-openapi.json"}
        assert generation_ready, "Both definitions must permit local generation"
        assert document_names == expected_documents, "Review must include both original and normalized documents"

    assert control.approved, "Public documentation and field declarations should survive review"
    assert not result.approved, f"Generation readiness bypassed privacy review of {location}"


def _inventory_vocabulary() -> frozenset[str]:
    """Return vetted terms, notes and the digest of the fixed public inventory capture."""
    # Pin the known source instead of trusting whatever digest the candidate supplies.
    return frozenset(
        {
            "Form inventories and blocked request shapes remain evidence, not manufactured API contracts.",
            "Readiness means a structurally valid generation input, not live compatibility.",
            "e4c77c0e56bd07158ef2a12941b01f5270976db31b57611b243c34c4adf204ba",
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


def _api_candidate(description: str) -> Manifest:
    """Return a ready normalized service with its original documents and source metadata.

    Args:
        description: Response documentation in the supplied definition.
    """
    # The password field describes a wire name without supplying a value.
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "paths": {"/items": {"get": {"responses": {"200": {"description": description}}}}},
        "components": {"schemas": {"Login": {"type": "object", "properties": {"password": {"type": "string"}}}}},
    }
    artifact = Artifact.create("inventory.json", "openapi", json.dumps(definition), "external")
    service = Service.create("openapi", "https://inventory.test/", artifact.id)

    # Reproduce the public capture digest independently of the test run time.
    capture = Manifest.create((artifact,), (service,), created_at="2026-01-01T00:00:00Z")
    return normalize_manifest(capture)


def _change_one_location(public: Manifest, location: str) -> Manifest:
    """Return one changed candidate with valid IDs, hashes and references.

    Args:
        public: Normalized control from a trusted synthetic definition.
        location: Original or derived document, normalization note, producer or source digest.
    """
    # Changes outside the files must leave the original service untouched.
    if location == "note":
        normalization = replace(public.normalization, notes=("Cypress",))
        return replace(public, normalization=normalization)
    if location == "source":
        source = replace(public.source_manifests[0], sha256=sha256("different capture"))
        return replace(public, source_manifests=(source,))
    if location == "producer":
        producer = replace(public.producer, name="Birch")
        return replace(public, producer=producer)

    # Rebuild dependent references so integrity validation still succeeds.
    return _change_document(public, location)


def _change_document(public: Manifest, location: str) -> Manifest:
    """Return a changed inventory definition with consistent file and service references.

    Args:
        public: Ready synthetic service with one original and one normalized file.
        location: Either original or normalized. Other names raise ValueError.
    """
    original, normalized = public.artifacts
    service = public.services[0]

    # Only the original file is a parent of another document.
    if location == "original":
        content = original.content.replace("List items", "Orchard membership")
        original = Artifact.create(original.name, original.kind, content, "external")
        provenance = replace(normalized.provenance, derived_from=(original.id,))
        normalized = replace(normalized, provenance=provenance)
        service = replace(service, source_schema_artifact=original.id)
    elif location == "normalized":
        content = normalized.content.replace("List items", "River membership")
        normalized = Artifact.create(normalized.name, normalized.kind, content, "normalized", derived_from=(original.id,))
        service = replace(service, schema_artifact=normalized.id)
    else:
        raise ValueError("Expected an original or normalized file.")
    return replace(public, artifacts=(original, normalized), services=(service,))


def _manifest_bytes(manifest: Manifest) -> bytes:
    """Return the complete canonical UTF-8 manifest, including unassigned documents.

    Args:
        manifest: Validated synthetic capture or normalized service.
    """
    return encoded(manifest.to_dict()).encode()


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
    # A valid outer checksum isolates the review of the embedded text.
    artifact = Artifact.create("data.json", kind, document, "report")
    manifest = Manifest.create((artifact,))
    candidate = _manifest_bytes(manifest)
    vocabulary = frozenset({"data.json", "summary", "items", "Public", "password", "example", "log", "entries", "request", "url", "exchanges"})

    result = review_export("manifest.json", candidate, public_text=vocabulary)

    # No candidate value may escape through either diagnostic channel.
    streams = capsys.readouterr()
    expected_findings = {"Private or unresolved export content.", "Invalid or unsupported export content."}
    fixed_diagnostic = result.finding in expected_findings
    silent_review = not streams.out and not streams.err
    assert not result.approved, "An unresolved attachment passed review"
    assert fixed_diagnostic, "Unexpected review diagnostic"
    assert silent_review, "Review wrote candidate diagnostics to a stream"


def test_review_covers_provenance_and_rejects_unknown_evidence() -> None:
    """Require public source references and fail closed on unrecognized evidence fields."""
    # Change only the source metadata while preserving the archive bytes.
    location = "https://inventory.test/"
    vocabulary = frozenset({"data.har", "log", "entries", location})
    artifact = Artifact.create("data.har", "har", '{"log":{"entries":[]}}', "report", locations=(location,))
    data = Manifest.create((artifact,)).to_dict()
    provenance = data["artifacts"][0]["provenance"]
    control_bytes = encoded(data).encode()
    provenance["locations"] = ["https://inventory.test/private-record"]
    private_bytes = encoded(data).encode()
    provenance["locations"] = [location]
    provenance["evidence"] = [{"note": "Willow"}]
    unknown_bytes = encoded(data).encode()

    # A newly introduced field must never silently inherit approval.
    control = review_export("manifest.json", control_bytes, public_text=vocabulary)
    unknown_source = review_export("manifest.json", private_bytes, public_text=vocabulary)
    unknown_evidence = review_export("manifest.json", unknown_bytes, public_text=vocabulary)

    assert control.approved, "An empty archive with a public source should pass review"
    assert not unknown_source.approved, "A private source reference passed review"
    assert not unknown_evidence.approved, "Unknown evidence bypassed review"


@pytest.mark.parametrize("content", [b"\xff", b"[]", b'{"version":1,"version":1}', b"{}"], ids=["utf8", "array", "duplicate", "incomplete"])
def test_malformed_candidate_has_no_approval(content: bytes) -> None:
    """Reject malformed bytes without exposing parser messages.

    Args:
        content: Invalid UTF-8, JSON or manifest bytes.
    """
    # Checking the same invalid bytes must never turn a refusal into a match.
    result = review_export("manifest.json", content)
    matches_invalid_bytes = result.matches("manifest.json", content)

    assert not matches_invalid_bytes, "Invalid data matched an approval"
    assert result.finding == "Invalid or unsupported export content.", "Expected a fixed parser diagnostic"


def test_extension_cannot_disguise_credentials_as_field_declarations() -> None:
    """Withhold a populated password hidden under a public extension name."""
    # An extension can mimic a schema while carrying an actual credential.
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1", "x-extra": {"properties": {"password": "string"}}},
        "paths": {},
    }
    candidate = _definition_bytes(definition)
    vocabulary = frozenset(
        {"api.json", "openapi", "3.1.0", "info", "title", "Inventory", "version", "1", "x-extra", "properties", "password", "string", "paths"}
    )

    review = review_export("manifest.json", candidate, public_text=vocabulary)

    assert not review.approved, "An extension passed a credential off as a field declaration"


def _definition_bytes(definition: dict[str, object]) -> bytes:
    """Return a UTF-8 manifest containing one synthetic OpenAPI definition.

    Args:
        definition: JSON-compatible document to serialize with a fresh ID and checksum.
    """
    content = json.dumps(definition)
    artifact = Artifact.create("api.json", "openapi", content, "external")
    manifest = Manifest.create((artifact,))
    return _manifest_bytes(manifest)


def test_timestamp_cannot_carry_an_arbitrary_digit_sequence() -> None:
    """Withhold account-length fractional seconds even in schema-valid metadata."""
    # The format permits longer fractions than the generator emits.
    artifact = Artifact.create("report.json", "report", "{}", "report")
    manifest = Manifest.create((artifact,), created_at="2026-01-01T00:00:00.1234567890123456Z")
    candidate = _manifest_bytes(manifest)
    vocabulary = frozenset({"report.json"})

    review = review_export("manifest.json", candidate, public_text=vocabulary)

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
    public_manifest = Manifest.create((public_file,))
    private_manifest = Manifest.create((private_file,))
    public_bytes = _manifest_bytes(public_manifest)
    private_bytes = _manifest_bytes(private_manifest)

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
    candidate = _definition_bytes(definition)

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
        location: "property", "parameter" or "reference". Other values raise ValueError.
        include_pattern: Whether to include the synthetic value constraint.
    """
    if location not in {"property", "parameter", "reference"}:
        raise ValueError("Expected property, parameter or reference.")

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
    return _definition_bytes(definition)


@pytest.mark.parametrize(
    ("components", "expected_approval"),
    [
        pytest.param({"schemas": {"Login": {"firstName": "Public"}}}, False, id="unrecognized-account-member"),
        pytest.param({"schemas": {"Login": {"sample": "Public"}}}, False, id="unrecognized-sample"),
        pytest.param({"schemas": {"properties": {"example": {"title": "Public"}}}}, False, id="component-example"),
        pytest.param({"schemas": {"properties": {"default": {"title": "Public"}}}}, False, id="component-default"),
        pytest.param({"schemas": {"Login": {"properties": {"properties": {"example": {"title": "Public"}}}}}}, False, id="field-example"),
        pytest.param({"schemas": {"Login": {"properties": {"properties": {"type": "string"}}}}}, True, id="field-named-properties"),
        pytest.param({"headers": {"X-API-Key": {"schema": {"type": "string"}}}}, True, id="credential-header"),
        pytest.param({"securitySchemes": {"ApiKey": {"type": "apiKey", "name": "X-API-Key", "in": "header"}}}, True, id="security-scheme"),
    ],
)
def test_openapi_declaration_names_do_not_change_value_review(components: dict[str, object], expected_approval: bool) -> None:
    """Distinguish component and wire names from keywords that introduce values.

    Args:
        components: Synthetic OpenAPI schema, header or security scheme definitions.
        expected_approval: True for declarations without private or unsupported values.
    """
    # Every token is trusted independently, so only its position can determine the result.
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
            "firstName",
            "sample",
            "Public",
            "properties",
            "example",
            "default",
            "type",
            "string",
            "headers",
            "X-API-Key",
            "schema",
            "securitySchemes",
            "ApiKey",
            "apiKey",
            "name",
            "in",
            "header",
        }
    )
    definition = {"openapi": "3.1.0", "info": {"title": "Inventory", "version": "1"}, "paths": {}, "components": components}
    candidate = _definition_bytes(definition)

    # Check the complete manifest so the normal OpenAPI validator runs first.
    decision = review_export("manifest.json", candidate, public_text=vocabulary)

    assert decision.approved is expected_approval, "Review confused an OpenAPI declaration with its value"


@pytest.mark.parametrize("location", ["components", "response"])
@pytest.mark.parametrize("member", ["parameters", "requestBody"])
def test_openapi_links_cannot_supply_private_request_values(location: str, member: str) -> None:
    """Keep literal link values private without blocking ordinary request declarations.

    Args:
        location: Reusable component or operation response containing a link.
        member: Link parameters or request body populated with a synthetic account value.
    """
    # Use the same public vocabulary for the request declaration and the linked request.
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
            "/items",
            "post",
            "operationId",
            "run",
            "parameters",
            "name",
            "firstName",
            "in",
            "query",
            "schema",
            "type",
            "string",
            "requestBody",
            "content",
            "application/json",
            "responses",
            "200",
            "description",
            "Public",
            "components",
            "links",
            "Login",
        }
    )
    parameter = {"name": "firstName", "in": "query", "schema": {"type": "string"}}
    body = {"content": {"application/json": {"schema": {"type": "string"}}}}
    response = {"description": "Public"}
    operation = {"operationId": "run", "parameters": [parameter], "requestBody": body, "responses": {"200": response}}
    definition = {"openapi": "3.1.0", "info": {"title": "Inventory", "version": "1"}, "paths": {"/items": {"post": operation}}}
    control_bytes = _definition_bytes(definition)

    # A link can put literal data in a request even when no example keyword is present.
    links = {"Login": {"operationId": "run", member: {"firstName": "Public"}}}
    if location == "components":
        definition["components"] = {"links": links}
    else:
        response["links"] = links
    candidate_bytes = _definition_bytes(definition)

    control = review_export("manifest.json", control_bytes, public_text=vocabulary)
    result = review_export("manifest.json", candidate_bytes, public_text=vocabulary)

    assert control.approved, "A value-free request declaration should pass review"
    assert not result.approved, "An OpenAPI link supplied an unreviewed account value"


def test_empty_security_requirement_can_reference_an_api_key() -> None:
    """Approve an API key scheme and its empty scope list without supplying credentials."""
    # The scheme name is a reference in the security requirement, never a header value.
    scheme = {"type": "apiKey", "name": "X-API-Key", "in": "header"}
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "paths": {},
        "components": {"securitySchemes": {"ApiKey": scheme}},
        "security": [{"ApiKey": []}],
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
            "securitySchemes",
            "ApiKey",
            "type",
            "apiKey",
            "name",
            "X-API-Key",
            "in",
            "header",
            "security",
        }
    )
    candidate = _definition_bytes(definition)

    result = review_export("manifest.json", candidate, public_text=vocabulary)

    assert result.approved, "An empty security requirement was mistaken for a supplied API key"


@pytest.mark.parametrize(
    ("section", "declarations", "expected"),
    [
        ("paths", {"/user": {}}, True),
        ("paths", {"/items": {"get": {"responses": {"default": {"description": "Public"}}}}}, True),
        ("components", {"responses": {"user": {"description": "Public", "headers": {"X-API-Key": {"schema": {"type": "string"}}}}}}, True),
        ("components", {"requestBodies": {"default": {"content": {"application/json": {"schema": {"type": "string"}}}}}}, True),
        ("components", {"callbacks": {"user": {"{$request.body#/user}": {}}}}, True),
        ("components", {"pathItems": {"user": {}}}, True),
        ("components", {"headers": {"X-API-Key": {"schema": {"type": "string", "default": "Public"}}}}, False),
        ("components", {"responses": {"headers": {"description": "Public", "x-extra": {}}}}, False),
        ("paths", {"/user": {"get": {"responses": {"x-extra": {"description": "Public"}}}}}, False),
        ("paths", {"x-extra": {}}, False),
        ("components", {"requestBodies": {"user": {"content": {"application/json; charset=utf-8": {"schema": {"type": "string"}}}}}}, True),
        ("components", {"requestBodies": {"user": {"content": {"x-extra": {"schema": {"type": "string"}}}}}}, False),
    ],
)
def test_public_names_are_reviewed_in_their_declaration_context(section: str, declarations: dict[str, object], expected: bool) -> None:
    """Review names as declarations only in supported OpenAPI maps.

    Args:
        section: Root paths or components member.
        declarations: Synthetic declarations with independently trusted vocabulary.
        expected: Whether the declaration has only public names and supported values.
    """
    # Trust the spelling of every test word to isolate its role in the definition.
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
            "/user",
            "/items",
            "get",
            "responses",
            "default",
            "description",
            "Public",
            "user",
            "headers",
            "X-API-Key",
            "schema",
            "type",
            "string",
            "requestBodies",
            "content",
            "application/json",
            "application/json; charset=utf-8",
            "callbacks",
            "{$request.body#/user}",
            "pathItems",
            "x-extra",
        }
    )
    definition = {"openapi": "3.1.0", "info": {"title": "Inventory", "version": "1"}, "paths": {}, section: declarations}
    candidate = _definition_bytes(definition)

    decision = review_export("manifest.json", candidate, public_text=vocabulary)

    assert decision.approved is expected, "The review confused a declaration name with data inside its definition"


@pytest.mark.parametrize("sample", [False, True], ids=["declaration", "private-example"])
def test_multipart_encoding_headers_use_header_declarations(sample: bool) -> None:
    """Review multipart encoding headers with the same rules as response headers.

    Args:
        sample: Whether the header supplies a literal example.
    """
    # The encoding entry identifies a field of the multipart request body.
    header = {"schema": {"type": "string"}}
    if sample:
        header["example"] = "Public"
    media = {"schema": {"type": "object", "properties": {"file": {"type": "string"}}}, "encoding": {"file": {"headers": {"X-API-Key": header}}}}
    body = {"content": {"multipart/form-data": media}}
    definition = {"openapi": "3.1.0", "info": {"title": "Inventory", "version": "1"}, "paths": {}, "components": {"requestBodies": {"user": body}}}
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
            "requestBodies",
            "user",
            "content",
            "multipart/form-data",
            "schema",
            "type",
            "object",
            "properties",
            "file",
            "string",
            "encoding",
            "headers",
            "X-API-Key",
            "example",
            "Public",
        }
    )
    candidate = _definition_bytes(definition)

    decision = review_export("manifest.json", candidate, public_text=vocabulary)

    expected_approval = not sample
    assert decision.approved is expected_approval, "Multipart review confused a header name with its example"


@pytest.mark.parametrize("location", ["parameter", "header", "operation", "path", "response", "encoding"])
@pytest.mark.parametrize(
    ("media", "sample", "expected"),
    [
        ("application/vnd.example.user", False, True),
        ("bogus", False, False),
        ("application/vnd.example.user", True, False),
    ],
)
def test_parameter_and_header_content_checks_media_names_and_values(location: str, media: str, sample: bool, expected: bool) -> None:
    """Check the same media type and private sample in each supported declaration.

    Args:
        location: Reusable parameter or header, path or operation parameter, response header or multipart header.
        media: Vetted candidate media name whose syntax still requires validation.
        sample: Whether to include a populated example.
        expected: Whether the complete candidate should receive approval.
    """
    # Both the malformed name and synthetic sample appear in the trusted documentation.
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
            "/items",
            "get",
            "components",
            "responses",
            "200",
            "description",
            "Public",
            "headers",
            "X-API-Key",
            "parameters",
            "name",
            "in",
            "query",
            "item",
            "content",
            "schema",
            "type",
            "string",
            "example",
            "application/vnd.example.user",
            "bogus",
            "requestBodies",
            "multipart/form-data",
            "properties",
            "object",
            "encoding",
        }
    )
    schema = {"type": "string"}
    if sample:
        schema["example"] = "Public"
    content = {media: {"schema": schema}}
    definition = _parameter_or_header_document(location, content)
    candidate = _definition_bytes(definition)

    decision = review_export("manifest.json", candidate, public_text=vocabulary)

    assert decision.approved is expected, f"Media review returned the wrong decision for {location}"


def _parameter_or_header_document(location: str, content: dict[str, object]) -> dict[str, object]:
    """Return an OpenAPI document carrying the supplied content at the selected location.

    Args:
        location: One of parameter, header, operation, path, response or encoding. Other names raise KeyError.
        content: Media type names mapped to media declarations.
    """
    # Each location shares the same content and differs only in its surrounding OpenAPI structure.
    header = {"content": content}
    headers = {"X-API-Key": header}
    parameter = {"name": "item", "in": "query", "content": content}
    response = {"description": "Public"}
    multipart = {"schema": {"type": "object", "properties": {"item": {"type": "string"}}}, "encoding": {"item": {"headers": headers}}}
    locations = {
        "parameter": {"components": {"parameters": {"item": parameter}}},
        "header": {"components": {"headers": headers}},
        "path": {"paths": {"/items": {"parameters": [parameter]}}},
        "operation": {"paths": {"/items": {"get": {"parameters": [parameter], "responses": {"200": response}}}}},
        "response": {"paths": {"/items": {"get": {"responses": {"200": {**response, "headers": headers}}}}}},
        "encoding": {"components": {"requestBodies": {"item": {"content": {"multipart/form-data": multipart}}}}},
    }
    return {"openapi": "3.1.0", "info": {"title": "Inventory", "version": "1"}, "paths": {}, **locations[location]}


@pytest.mark.parametrize(
    ("components", "expected"),
    [
        ({"schemas": {"PublicAlias": True}}, True),
        ({"schemas": {"PublicAlias": {"properties": {"user": False}}}}, True),
        ({"callbacks": {"PublicAlias": {"$ref": "#/components/callbacks/PublicCallback"}}}, False),
        ({"callbacks": {"PublicCallback": {"$ref": "#/components/callbacks/PublicCallback"}}}, False),
        (
            {
                "callbacks": {
                    "PublicCallback": {},
                    "PublicAlias": {"$ref": "#/components/callbacks/PublicCallback", "summary": "Public", "description": "Public"},
                }
            },
            True,
        ),
        ({"callbacks": {"PublicCallback": {}, "PublicAlias": {"$ref": "#/components/callbacks/PublicCallback"}}}, True),
        ({"callbacks": {"PublicCallback": {}, "PublicAlias": {"$ref": "#/components/callbacks/PublicCallback", "x-extra": "Public"}}}, False),
        ({"parameters": {"user": True}}, False),
    ],
)
def test_schema_booleans_and_callback_references(components: dict[str, object], expected: bool) -> None:
    """Review boolean schemas and local callback aliases in their respective positions.

    Args:
        components: Vetted declaration names with synthetic schemas or callback references.
        expected: Whether the declaration kind permits the supplied structure.
    """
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
            "callbacks",
            "PublicCallback",
            "PublicAlias",
            "description",
            "summary",
            "$ref",
            "#/components/callbacks/PublicCallback",
            "schemas",
            "properties",
            "user",
            "parameters",
            "x-extra",
            "Public",
        }
    )
    definition = {"openapi": "3.1.0", "info": {"title": "Inventory", "version": "1"}, "paths": {}, "components": components}
    decision = review_export("manifest.json", _definition_bytes(definition), public_text=vocabulary)

    assert decision.approved is expected, "Schema or callback review accepted the wrong value shape"


@pytest.mark.parametrize(
    ("scope", "description", "expected"), [("read", "Public", True), ("user", "Public", True), ("email", "Public", True), ("user", "Unreviewed", False)]
)
def test_oauth_scope_names_require_reviewed_descriptions(scope: str, description: str, expected: bool) -> None:
    """Treat scope keys as names and check the associated documentation.

    Args:
        scope: Public OAuth scope name.
        description: Public or unreviewed description.
        expected: Whether review should approve the complete document.
    """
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
            "securitySchemes",
            "Login",
            "type",
            "oauth2",
            "flows",
            "implicit",
            "authorizationUrl",
            "https://inventory.test/auth",
            "scopes",
            "read",
            "email",
            "user",
            "Public",
        }
    )
    flow = {"authorizationUrl": "https://inventory.test/auth", "scopes": {scope: description}}
    scheme = {"type": "oauth2", "flows": {"implicit": flow}}
    definition = {"openapi": "3.1.0", "info": {"title": "Inventory", "version": "1"}, "paths": {}, "components": {"securitySchemes": {"Login": scheme}}}
    decision = review_export("manifest.json", _definition_bytes(definition), public_text=vocabulary)

    assert decision.approved is expected, "OAuth scope documentation received the wrong decision"


def test_operation_callback_can_reference_a_vetted_callback() -> None:
    """Approve an operation callback referencing a checked local component."""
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
            "/items",
            "get",
            "responses",
            "200",
            "description",
            "Public",
            "components",
            "callbacks",
            "PublicCallback",
            "PublicAlias",
            "$ref",
            "#/components/callbacks/PublicCallback",
        }
    )
    alias = {"$ref": "#/components/callbacks/PublicCallback"}
    operation = {"responses": {"200": {"description": "Public"}}, "callbacks": {"PublicAlias": alias}}
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "paths": {"/items": {"get": operation}},
        "components": {"callbacks": {"PublicCallback": {}}},
    }
    decision = review_export("manifest.json", _definition_bytes(definition), public_text=vocabulary)

    assert decision.approved, "Review refused a vetted operation callback reference"


@pytest.mark.parametrize(
    ("section", "sibling", "expected"),
    [
        ("parameters", {"sample": "Public"}, False),
        ("responses", {"sample": "Public"}, False),
        ("requestBodies", {"sample": "Public"}, False),
        ("headers", {"sample": "Public"}, False),
        ("securitySchemes", {"sample": "Public"}, False),
        ("parameters", {}, True),
        ("schemas", {"type": "string"}, True),
        ("pathItems", {"description": "Public"}, True),
        ("pathItems", {"sample": "Public"}, False),
    ],
)
def test_reference_siblings_follow_the_declaration_kind(section: str, sibling: dict[str, object], expected: bool) -> None:
    """Allow supported Schema and Path Item siblings and withhold unknown Reference Object members.

    Args:
        section: Component collection containing the reference and its local target.
        sibling: Additional members stored beside the reference.
        expected: Whether these members can be exported in the selected declaration.
    """
    targets = {
        "parameters": {"name": "Item", "in": "query", "schema": {"type": "string"}},
        "schemas": {"type": "string"},
        "pathItems": {},
        "requestBodies": {"content": {}},
        "headers": {"schema": {"type": "string"}},
        "securitySchemes": {"type": "http", "scheme": "basic"},
        "responses": {"description": "Public"},
    }
    version = "3.1.0" if section in {"schemas", "pathItems"} else "3.0.3"
    pointer = f"#/components/{section}/Item"
    vocabulary = frozenset(
        {
            "api.json",
            "openapi",
            "3.0.3",
            "3.1.0",
            "info",
            "title",
            "Inventory",
            "version",
            "1",
            "paths",
            "components",
            "Item",
            "Alias",
            section,
            pointer,
            "$ref",
            "type",
            "string",
            "name",
            "in",
            "query",
            "schema",
            "get",
            "responses",
            "200",
            "description",
            "Public",
            "sample",
            "content",
            "scheme",
            "http",
            "basic",
        }
    )
    declarations = {"Item": targets[section], "Alias": {"$ref": pointer, **sibling}}
    definition = {"openapi": version, "info": {"title": "Inventory", "version": "1"}, "paths": {}, "components": {section: declarations}}

    decision = review_export("manifest.json", _definition_bytes(definition), public_text=vocabulary)

    assert decision.approved is expected, f"Review mishandled a reference sibling in {section}"


@pytest.mark.parametrize(
    ("pointer", "trust_original", "expected"),
    [
        ("#/components/callbacks/Public%2ECallback", True, True),
        ("#/components/callbacks/Public%2ECallback", False, False),
        ("#/components/callbacks/Public%252ECallback", True, False),
    ],
)
def test_callback_aliases_decode_fragments_once(pointer: str, trust_original: bool, expected: bool) -> None:
    """Resolve encoded callback names for reusable and operation-level references.

    Args:
        pointer: Fragment spelling used in the serialized document.
        trust_original: Whether the supplied spelling was independently vetted.
        expected: Whether the callback chain is both resolvable and public.
    """
    # The operation uses the alias, so the graph and the direct reference must agree.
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
            "/items",
            "get",
            "responses",
            "200",
            "description",
            "Public",
            "components",
            "callbacks",
            "Public.Callback",
            "Alias",
            "Call",
            "$ref",
            "#/components/callbacks/Public.Callback",
            "#/components/callbacks/Alias",
        }
    )
    if trust_original:
        vocabulary |= {pointer}
    aliases = {"Public.Callback": {}, "Alias": {"$ref": pointer}}
    operation = {"responses": {"200": {"description": "Public"}}, "callbacks": {"Call": {"$ref": "#/components/callbacks/Alias"}}}
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "paths": {"/items": {"get": operation}},
        "components": {"callbacks": aliases},
    }

    decision = review_export("manifest.json", _definition_bytes(definition), public_text=vocabulary)

    assert decision.approved is expected, "Review failed to distinguish callback resolution from approval of the original bytes"


@pytest.mark.parametrize(
    ("section", "target", "expected"),
    [
        ("responses", "responses/Item", True),
        ("responses", "responses/Missing", False),
        ("responses", "responses/Alias", False),
        ("responses", "headers/Item", False),
        ("headers", "headers/Item", True),
        ("headers", "headers/Missing", False),
        ("headers", "headers/Alias", False),
        ("headers", "parameters/Item", False),
        ("parameters", "parameters/Item", True),
        ("parameters", "headers/Item", False),
    ],
)
def test_component_aliases_require_a_resolved_target_of_the_declared_kind(
    section: str,
    target: str,
    expected: bool,
) -> None:
    """Withhold missing, circular or mismatched references even when all text is public.

    Args:
        section: Responses, headers or parameters collection that owns the alias.
        target: Component collection and name reached through the intermediate reference.
        expected: Whether the chain ends at a concrete declaration of the correct kind.
    """
    # Keep every pointer public so only resolution and declaration kind affect approval.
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
            "responses",
            "headers",
            "parameters",
            "Item",
            "Alias",
            "Intermediate",
            "$ref",
            "description",
            "Public",
            "schema",
            "type",
            "string",
            "name",
            "in",
            "query",
            "#/components/responses/Item",
            "#/components/responses/Missing",
            "#/components/responses/Alias",
            "#/components/headers/Item",
            "#/components/parameters/Item",
            "#/components/headers/Missing",
            "#/components/headers/Alias",
            "#/components/responses/Intermediate",
            "#/components/headers/Intermediate",
            "#/components/parameters/Intermediate",
        }
    )
    components: dict[str, dict[str, object]] = {
        "responses": {"Item": {"description": "Public"}},
        "headers": {"Item": {"schema": {"type": "string"}}},
        "parameters": {"Item": {"name": "Item", "in": "query", "schema": {"type": "string"}}},
    }
    components[section]["Alias"] = {"$ref": f"#/components/{section}/Intermediate"}
    components[section]["Intermediate"] = {"$ref": f"#/components/{target}"}
    definition = {"openapi": "3.1.0", "info": {"title": "Inventory", "version": "1"}, "paths": {}, "components": components}

    # Exercise the complete manifest review, including embedded document validation.
    decision = review_export("manifest.json", _definition_bytes(definition), public_text=vocabulary)

    assert decision.approved is expected, f"Review mishandled the {section} alias chain ending at {target}"


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("#/components/pathItems/Item", True),
        ("#/components/pathItems/Missing", False),
        ("#/components/pathItems/Alias", False),
        ("#/paths/~1items", True),
        ("#/webhooks/Item", True),
    ],
)
def test_reusable_path_item_requires_a_concrete_local_target(target: str, expected: bool) -> None:
    """Approve a path alias only if its pointer reaches a concrete Path Item.

    Args:
        target: Vetted local pointer to a reusable path, endpoint or webhook.
        expected: Whether the pointer resolves without a cycle.
    """
    # Include each supported location so the target alone determines the result.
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
            "/items",
            "components",
            "pathItems",
            "webhooks",
            "Item",
            "Alias",
            "$ref",
            "#/components/pathItems/Item",
            "#/components/pathItems/Missing",
            "#/components/pathItems/Alias",
            "#/paths/~1items",
            "#/webhooks/Item",
        }
    )
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "paths": {"/items": {}},
        "webhooks": {"Item": {}},
        "components": {"pathItems": {"Item": {}, "Alias": {"$ref": target}}},
    }

    decision = review_export("manifest.json", _definition_bytes(definition), public_text=vocabulary)

    assert decision.approved is expected, f"Review mishandled the Path Item pointer {target}"


def test_path_item_reference_preserves_a_public_operation_sibling() -> None:
    """Approve an OpenAPI 3.0 path that adds a public GET beside its reference."""
    # The 3.0 validator permits operation siblings on inline paths.
    vocabulary = frozenset(
        {
            "api.json",
            "openapi",
            "3.0.3",
            "info",
            "title",
            "Inventory",
            "version",
            "1",
            "paths",
            "/items",
            "/alias",
            "$ref",
            "#/paths/~1items",
            "get",
            "responses",
            "200",
            "description",
            "Public",
        }
    )
    operation = {"responses": {"200": {"description": "Public"}}}
    definition = {
        "openapi": "3.0.3",
        "info": {"title": "Inventory", "version": "1"},
        "paths": {"/items": {}, "/alias": {"$ref": "#/paths/~1items", "get": operation}},
    }

    decision = review_export("manifest.json", _definition_bytes(definition), public_text=vocabulary)

    assert decision.approved, "Review withheld a supported GET beside a Path Item reference"


def test_export_withholds_a_valid_reference_to_an_inline_response() -> None:
    """Withhold a public response alias whose target falls outside reusable responses."""
    # Trust every term, including the exact pointer to the GET response.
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
            "/items",
            "get",
            "responses",
            "200",
            "description",
            "Public",
            "components",
            "Alias",
            "$ref",
            "#/paths/~1items/get/responses/200",
        }
    )
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "paths": {"/items": {"get": {"responses": {"200": {"description": "Public"}}}}},
        "components": {"responses": {"Alias": {"$ref": "#/paths/~1items/get/responses/200"}}},
    }

    # Confirm that ordinary OpenAPI validation accepts the document before export review.
    candidate = _definition_bytes(openapi_document(definition))
    decision = review_export("manifest.json", candidate, public_text=vocabulary)

    assert not decision.approved, "Review approved an alias to an unsupported inline response target"


@pytest.mark.parametrize(
    "keyword",
    ["additionalProperties", "properties", "items", "allOf", "anyOf", "oneOf", "not", "prefixItems", "contains", "if", "then", "else"],
)
@pytest.mark.parametrize("target", ["Missing", "Leaf"])
def test_schema_positions_require_an_existing_target(keyword: str, target: str) -> None:
    """Approve a vetted schema reference only when its target exists.

    Args:
        keyword: Schema keyword that contains the reference directly, by name or in a list.
        target: Leaf for a declared schema or Missing for an absent one.
    """
    # Match each keyword's shape while changing only the pointer between paired cases.
    reference = {"$ref": f"#/components/schemas/{target}"}
    schema: dict[str, object] = {keyword: reference}
    if keyword == "properties":
        schema[keyword] = {"child": reference}
    if keyword in {"allOf", "anyOf", "oneOf", "prefixItems"}:
        schema[keyword] = [reference]
    if keyword == "additionalProperties":
        schema["type"] = "object"

    approved = _schema_reference_approved(schema)

    expected = target == "Leaf"
    assert approved is expected, f"Review mishandled the {keyword} reference to {target}"


@pytest.mark.parametrize(
    ("pointer", "expected"),
    [
        ("#/components/schemas/Item", True),
        ("#/components/schemas/Anything", True),
        ("#/components/schemas/Nothing", True),
        ("#/components/schemas/Leaf/properties/child", True),
        ("#/components/schemas/Leaf/properties/absent", False),
        ("#/components/schemas/Leaf/properties", False),
        ("#/components/responses/Public", False),
    ],
)
def test_schema_references_distinguish_recursive_and_nested_schemas_from_other_targets(pointer: str, expected: bool) -> None:
    """Keep recursive and boolean schemas usable while withholding non-schema targets.

    Args:
        pointer: Vetted local reference used for additional object properties.
        expected: Whether the pointer identifies a schema, including the enclosing object.
    """
    # A recursive object can contain another instance of itself under any key.
    schema = {"type": "object", "additionalProperties": {"$ref": pointer}}

    approved = _schema_reference_approved(schema)

    assert approved is expected, f"Review misclassified the schema target {pointer}"


def _schema_reference_approved(schema: dict[str, object]) -> bool:
    """Return whether export review approves a synthetic definition containing Item.

    Args:
        schema: OpenAPI 3.1 Item schema with a local reference under a supported keyword.
    """
    # Trust even missing and wrong-kind pointers to isolate reference resolution.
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
            "Item",
            "Leaf",
            "Anything",
            "Nothing",
            "responses",
            "Public",
            "description",
            "type",
            "object",
            "string",
            "properties",
            "child",
            "additionalProperties",
            "items",
            "allOf",
            "anyOf",
            "oneOf",
            "not",
            "prefixItems",
            "contains",
            "if",
            "then",
            "else",
            "$ref",
            "#/components/schemas/Item",
            "#/components/schemas/Leaf",
            "#/components/schemas/Missing",
            "#/components/schemas/Anything",
            "#/components/schemas/Nothing",
            "#/components/schemas/Leaf/properties/child",
            "#/components/schemas/Leaf/properties/absent",
            "#/components/schemas/Leaf/properties",
            "#/components/responses/Public",
        }
    )
    leaf = {"properties": {"child": {"type": "string"}}}
    schemas = {"Item": schema, "Leaf": leaf, "Anything": True, "Nothing": False}
    definition = {
        "openapi": "3.1.0",
        "info": {"title": "Inventory", "version": "1"},
        "paths": {},
        "components": {"schemas": schemas, "responses": {"Public": {"description": "Public"}}},
    }

    # Review a complete manifest with fresh hashes for each changed definition.
    decision = review_export("manifest.json", _definition_bytes(definition), public_text=vocabulary)
    return decision.approved
