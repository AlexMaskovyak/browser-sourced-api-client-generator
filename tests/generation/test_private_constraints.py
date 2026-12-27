"""Check that private constraints stop publication while ordinary API contracts survive."""

import json
from pathlib import Path

import pytest
from graphql import parse

from tests.support.package_privacy import assert_excludes_samples, record_definition
from website_client.browser import BrowserError
from website_client.generation import generate_openapi_client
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
    output = tmp_path / "client"

    # Exercise the publication entry point so a late failure cannot leave a package behind.
    with pytest.raises(BrowserError) as rejection:
        generate_openapi_client(output, "record-client", source)

    # Check the exception and both streams without displaying the credential on failure.
    streams = capsys.readouterr()
    diagnostics = str(rejection.value) + streams.out + streams.err
    assert_excludes_samples(diagnostics.encode(), (credential.encode(),), "OpenAPI pattern diagnostics")
    assert not output.exists(), "A rejected credential pattern must leave the project directory absent."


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
    with pytest.raises(BrowserError):
        package_openapi(source)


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


def test_basic_information_survives_as_plain_documentation() -> None:
    """Keep ordinary prose beginning with Basic when no credentials follow."""
    # Use the same leading word as the HTTP authentication scheme.
    definition = record_definition()
    description = "Basic information about the record."
    definition["info"]["description"] = description
    source = json.dumps(definition)

    prepared = package_openapi(source)

    # The public description should remain useful to a client author.
    published_description = prepared["info"]["description"]
    assert published_description == description, "Generation removed safe introductory text."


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


def test_graphql_integer_pagination_keeps_defaults_and_literal_limits() -> None:
    """Allow integer pagination in schema defaults, operation defaults and direct arguments."""
    # Use both supported ways to supply a page size in one query.
    schema = "type Query { records(limit: Int = 10): [String!]! }"
    document = parse("query Read($limit: Int = 20) { first: records(limit: $limit) second: records(limit: 30) }")

    # Both inputs must survive the checks used before GraphQL generation.
    prepared = package_schema(schema)
    check_operation_values(document)

    # Formatting can change while the declared default must stay the same.
    assert "limit: Int = 10" in prepared, "The published schema lost the default page size."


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
