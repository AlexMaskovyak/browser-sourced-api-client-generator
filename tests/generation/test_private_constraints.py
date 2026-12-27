"""Check that private constraints stop publication while ordinary API contracts survive."""

import base64
import json
from pathlib import Path

import pytest
from graphql import parse

from tests.support.package_privacy import assert_excludes_samples, record_definition
from website_client.browser import BrowserError
from website_client.generation import generate, generate_openapi_client
from website_client.package_privacy import check_operation_values, package_openapi, package_schema
from website_client.private_fields import private_field


def test_session_token_pattern_fails_without_publication_or_disclosure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Reject a credential encoded as a literal pattern without echoing it or publishing a project.

    Args:
        tmp_path: Empty temporary directory for the requested client.
        capsys: Captures generator output on both text streams.
    """
    # An exact match embeds the credential even though the parameter has no default.
    definition = record_definition()
    parameter = definition["paths"]["/record"]["get"]["parameters"][0]
    credential = "opaque-t9Z"
    parameter["name"] = "session_token"
    parameter["schema"]["pattern"] = f"^{credential}$"
    source = json.dumps(definition)

    assert_private_constraint_rejected(source, credential, tmp_path / "client", capsys)


def assert_private_constraint_rejected(source: str, sample: str, output: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Require a private constraint error with no published project or leaked sample.

    Args:
        source: Valid OpenAPI JSON containing a private constraint.
        sample: Synthetic value forbidden in the exception and command output.
        output: New directory requested for the generated project.
        capsys: Fixture to read and clear both generator streams.
    """
    # Exercise the publication entry point so a late failure cannot leave a package behind.
    with pytest.raises(BrowserError) as rejection:
        generate_openapi_client(output, "record-client", source)

    # Check for disclosure before testing the reason, keeping raw diagnostics out of failures.
    streams = capsys.readouterr()
    reason = str(rejection.value)
    diagnostics = reason + streams.out + streams.err
    assert_excludes_samples(diagnostics.encode(), (sample.encode(),), "OpenAPI constraint diagnostics")
    rejected_constraint = "private defaults and constraints" in reason
    assert rejected_constraint, "Generation must reject the private constraint before invoking the SDK generator."
    assert not output.exists(), "A rejected private constraint must leave the project directory absent."


@pytest.mark.parametrize("field", ["session_token", "accountId"])
@pytest.mark.parametrize("constraint", ["default", "pattern", "const", "enum"])
def test_openapi_schema_name_cannot_mask_a_private_property(tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, constraint: str) -> None:
    """Reject private property constraints when a schema annotation suggests a public name.

    Args:
        tmp_path: Empty temporary directory for the requested client.
        capsys: Captures generator output on both text streams.
        field: Wire name for a session credential or account identifier.
        constraint: One of default, pattern, const or enum.
    """
    # Use a short value whose spelling alone does not identify it as private.
    sample = "opaque-t9Z"
    constraints = {"default": sample, "pattern": f"^{sample}$", "const": sample, "enum": [sample]}
    value = constraints[constraint]
    source = record_with_named_property(field, constraint, value)

    assert_private_constraint_rejected(source, sample, tmp_path / "client", capsys)


def record_with_named_property(field: str, constraint: str, value: str | list[str]) -> str:
    """Return OpenAPI 3.1 JSON for a response property with an extra name annotation.

    Args:
        field: Wire name of the response property.
        constraint: String schema keyword, one of default, pattern, const or enum.
        value: Literal default, pattern, constant or list of allowed strings.
    """
    # OpenAPI 3.1 permits extra schema keywords alongside the actual property name.
    definition = record_definition()
    definition["openapi"] = "3.1.0"
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    schema = response["content"]["application/json"]["schema"]
    schema["properties"][field] = {"type": "string", "name": "status", constraint: value}
    return json.dumps(definition)


def test_openapi_schema_name_preserves_a_public_property_default(tmp_path: Path) -> None:
    """Publish an ordinary status default even when the property has a name annotation.

    Args:
        tmp_path: Empty temporary directory for the generated project.
    """
    # Keep the same schema annotation as the rejected properties.
    source = record_with_named_property("account_status", "default", "active")
    output = tmp_path / "client"

    generate_openapi_client(output, "record-client", source)

    # Inspect the published wire name and its constraint after SDK generation.
    published = json.loads((output / "openapi.json").read_text())
    response = published["paths"]["/record"]["get"]["responses"]["200"]
    properties = response["content"]["application/json"]["schema"]["properties"]
    assert "account_status" in properties, "The public status property lost its wire name."
    assert properties["account_status"].get("default") == "active", "The public status default changed."


@pytest.mark.parametrize("location", ["parameters", "requestBody"])
def test_openapi_links_reject_embedded_request_data(location: str) -> None:
    """Reject a link that would send a stored credential or account record to another operation.

    Args:
        location: Link parameters for a token or requestBody for a record.
    """
    # A response link can supply data for the next request outside the parameter schemas.
    definition = record_definition()
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    payload = {"token": "opaque-t9Z"} if location == "parameters" else {"accountId": "entry-54Xf"}
    response["links"] = {"next": {"operationId": "get_record", location: payload}}
    source = json.dumps(definition)

    # Silently editing the link would change the request it describes.
    with pytest.raises(BrowserError, match="private request values"):
        package_openapi(source)


def test_response_link_rejects_private_text_after_a_runtime_expression() -> None:
    """Reject a response reference followed by a stored credential."""
    # A runtime expression prefix cannot make trailing request data safe to publish.
    credential = "opaque-t9Z"
    source = record_link_source(f"$response.body#/subject Bearer {credential}")

    # Require a privacy failure instead of accepting unrelated definition validation errors.
    with pytest.raises(BrowserError, match="private request values") as rejection:
        package_openapi(source)

    # The diagnostic must describe the issue without copying the original value.
    diagnostic = str(rejection.value).encode()
    assert_excludes_samples(diagnostic, (credential.encode(),), "OpenAPI link diagnostics")


def record_link_source(expression: str) -> str:
    """Return OpenAPI JSON with a response link supplying the next record filter.

    Args:
        expression: Value assigned to the optional z-last query parameter.
    """
    # Target a declared parameter so the same link can serve as a safe control.
    definition = record_definition()
    response = definition["paths"]["/record"]["get"]["responses"]["200"]
    response["links"] = {"next": {"operationId": "get_record", "parameters": {"z-last": expression}}}
    return json.dumps(definition)


def test_response_link_preserves_a_runtime_expression() -> None:
    """Keep a filter supplied by the next live response without storing a sample value."""
    # This expression refers only to a field name.
    expression = "$response.body#/subject"
    source = record_link_source(expression)

    prepared = package_openapi(source)

    # The published link must still point to the same response field.
    response = prepared["paths"]["/record"]["get"]["responses"]["200"]
    parameters = response["links"]["next"]["parameters"]
    assert parameters["z-last"] == expression, "The response link lost its runtime filter."


def test_account_schema_preserves_safe_status_choices() -> None:
    """Keep the status enum when its containing object describes an account."""
    # The status options describe the API and contain no customer identifiers.
    definition = record_definition()
    status = {"type": "string", "enum": ["active", "inactive"]}
    account = {"type": "object", "properties": {"status": status}}
    definition["components"] = {"schemas": {"Account": account}}
    source = json.dumps(definition)

    prepared = package_openapi(source)

    # Inspect the complete schema so losing the property or changing its type also fails.
    published_account = prepared["components"]["schemas"]["Account"]
    assert published_account == account, "The Account schema must keep both status options and their string type."


@pytest.mark.parametrize("description", ["Basic information about the record.", "Basic user information.", "Basic plan details."])
def test_basic_information_survives_as_plain_documentation(description: str) -> None:
    """Keep ordinary prose beginning with Basic when no credentials follow.

    Args:
        description: Public prose including words whose length could resemble encoded credentials.
    """
    # Use the same leading word as the HTTP authentication scheme.
    definition = record_definition()
    definition["info"]["description"] = description
    source = json.dumps(definition)

    prepared = package_openapi(source)

    # The public description should remain useful to a client author.
    published_description = prepared["info"]["description"]
    assert published_description == description, "Generation removed safe introductory text."


def test_padded_basic_credential_before_punctuation_is_removed() -> None:
    """Remove an encoded credential even when a period immediately follows its padding."""
    # Encode a disposable user and password with a length that requires base64 padding.
    definition = record_definition()
    credential = base64.b64encode(b"demo:example1")
    definition["info"]["description"] = f"Send Basic {credential.decode()}."
    source = json.dumps(definition)

    prepared = package_openapi(source)

    # Check the full document without displaying the encoded value in failures.
    published = json.dumps(prepared).encode()
    assert_excludes_samples(published, (credential,), "OpenAPI Basic documentation")


def test_camel_case_account_label_hides_its_identifier() -> None:
    """Remove an account identifier from prose even when its label uses camel case."""
    # Use a short identifier that cannot be recognized from length alone.
    definition = record_definition()
    account = "entry-54Xf"
    definition["info"]["description"] = f"accountId: {account}"
    source = json.dumps(definition)

    prepared = package_openapi(source)

    # Search the entire prepared document in case the text moved to another field.
    published = json.dumps(prepared).encode()
    assert_excludes_samples(published, (account.encode(),), "OpenAPI documentation")


def test_graphql_limit_variable_rejects_an_id_default() -> None:
    """Reject an embedded record ID even if the query variable looks like a page size."""
    # The operation assigns this variable to a record lookup.
    document = parse("query Read($limit: ID! = 7291042) { record(id: $limit) }")

    # Check the same parsed document used by both GraphQL generation paths.
    with pytest.raises(BrowserError):
        check_operation_values(document)


def test_graphql_limit_argument_rejects_an_id_default() -> None:
    """Reject a schema's embedded ID even if the field argument is called limit."""
    # The declared type distinguishes the identifier from an integer page size.
    schema = "type Query { record(limit: ID! = 7291042): String }"

    # A schema default also appears in the published definition.
    with pytest.raises(BrowserError):
        package_schema(schema)


@pytest.mark.parametrize("direct_id", [True, False], ids=["literal-id", "integer-default-used-as-id"])
def test_graphql_generation_rejects_record_ids_disguised_as_pagination(tmp_path: Path, direct_id: bool) -> None:
    """Reject numeric record identifiers even when an argument or variable is named limit.

    Args:
        tmp_path: Empty directory for the schema, operation and requested output.
        direct_id: True for an ID argument, False for an integer variable passed to id.
    """
    # Both operations are valid against their respective schemas.
    account = "7291042"
    if direct_id:
        schema = "type Query { record(limit: ID!): String }"
        query = f"query Read {{ record(limit: {account}) }}"
    else:
        schema = "type Query { record(id: Int!): String }"
        query = f"query Read($limit: Int! = {account}) {{ record(id: $limit) }}"

    # Require the privacy diagnostic so an unrelated upstream failure cannot satisfy the test.
    with pytest.raises(BrowserError, match="variables") as rejection:
        generate_record_client(tmp_path, schema, query)

    # A rejected request must leave no public output or account data in the error.
    diagnostic = str(rejection.value).encode()
    assert_excludes_samples(diagnostic, (account.encode(),), "GraphQL pagination diagnostics")
    output = tmp_path / "client"
    assert not output.exists(), "A disguised record identifier must stop publication."


def generate_record_client(directory: Path, schema: str, query: str) -> Path:
    """Write both GraphQL inputs and return the published project path or propagate BrowserError.

    Args:
        directory: Empty temporary directory for inputs and the client subdirectory.
        schema: Complete GraphQL schema text.
        query: Named operation accepted by the schema.
    """
    # Supply the schema and query through the same file inputs as a local build.
    schema_path = directory / "schema.graphql"
    schema_path.write_text(schema)
    operations_path = directory / "read.graphql"
    operations_path.write_text(query)

    # Generate into a fresh directory so failed publication remains observable.
    output = directory / "client"
    generate(output, schema=schema_path, operations=operations_path)
    return output


def test_graphql_integer_pagination_keeps_defaults_and_literal_limits(tmp_path: Path) -> None:
    """Allow integer pagination in schema defaults, operation defaults and direct arguments.

    Args:
        tmp_path: Empty directory for the schema, operation and published project.
    """
    # Use both supported ways to supply a page size in one query.
    schema = "type Query { records(limit: Int = 10): [String!]! }"
    query = "query Read($limit: Int = 20) { first: records(limit: $limit) second: records(limit: 30) }"

    output = generate_record_client(tmp_path, schema, query)

    # Formatting can change while all three page sizes must stay the same.
    published_schema = (output / "schema.graphql").read_text()
    published_query = (output / "operations.graphql").read_text()
    assert "limit: Int = 10" in published_schema, "The published schema lost the default page size."
    assert "$limit: Int = 20" in published_query, "The query lost its variable default."
    assert "records(limit: 30)" in published_query, "The query lost its literal page size."


@pytest.mark.parametrize(
    ("name", "expected_private"),
    [
        ("accountId", True),
        ("session_token", True),
        ("X-API-Key", True),
        ("employee_number", True),
        ("userName", True),
        ("account_status", False),
        ("token_type", False),
        ("pageSize", False),
    ],
)
def test_private_field_distinguishes_sensitive_names_from_safe_metadata(name: str, expected_private: bool) -> None:
    """Recognize credentials and personal identifiers while allowing status, type and pagination fields.

    Args:
        name: Representative wire field using a supported spelling or separator.
        expected_private: True for credentials or identifiers and False for public metadata.
    """
    # Exercise the shared name check directly so callers agree about these fields.
    observed_private = private_field(name)

    # Only field names appear in failures.
    assert observed_private is expected_private, f"Expected private classification {expected_private} for {name}."
