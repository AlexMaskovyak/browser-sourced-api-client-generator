"""Check package contents and failure messages for both OpenAPI and GraphQL."""

import hashlib
import json
from pathlib import Path

import pytest

from tests.support.package_privacy import assert_excludes_samples, assert_project_excludes_samples, record_definition
from website_client.browser import BrowserError
from website_client.cli import main
from website_client.discovery_manifest import write_manifest
from website_client.discovery_manifest.records import Artifact, Manifest, Service
from website_client.generation import generate
from website_client.package_privacy import package_openapi, package_schema

PRIVATE_GRAPHQL_NAME = "c13dce65efde49fc87c2f9b00294fe0e"


@pytest.mark.parametrize("label", ["Bearer", "tenant:", "tenantId:", "tenant_number:"])
def test_schema_descriptions_keep_safe_help_and_original_digest(tmp_path: Path, label: str) -> None:
    """The schema and SDK omit a private sample but keep useful field documentation.

    Args:
        tmp_path: Disposable schema, query and generated package directory.
        label: Bearer scheme or tenant label introducing the synthetic value.
    """
    # Exercise schema documentation and operation comments with one synthetic marker.
    sample = "opaque-q2Z"
    safe_help = "Return the current record."
    schema = tmp_path / "schema.graphql"
    schema.write_text(f'"{label} {sample}" type Query {{ "{safe_help}" record: String! }}')
    operations = tmp_path / "read.graphql"
    operations.write_text(f"query Read {{ record }} # {sample}")
    output = tmp_path / "client"

    # Record both digests before generation so changing either input would fail the test.
    schema_digest = hashlib.sha256(schema.read_bytes()).hexdigest()
    operations_digest = hashlib.sha256(operations.read_bytes()).hexdigest()

    report = generate(output, schema=schema, operations=operations)

    # Only the published copy should change.
    assert report["definitionSha256"] == schema_digest, "The report must identify the original schema."
    assert report["operationsSha256"] == operations_digest, "The report must identify the original operations."
    published_schema = (output / "schema.graphql").read_text()
    documented = safe_help in published_schema
    assert documented, "The published schema lost its safe field documentation."
    assert_project_excludes_samples(output, (sample.encode(),))


@pytest.mark.parametrize("with_schema", [True, False])
@pytest.mark.parametrize("numeric", [True, False])
def test_graphql_private_literals_fail_without_disclosing_values(tmp_path: Path, capsys: pytest.CaptureFixture[str], with_schema: bool, numeric: bool) -> None:
    """Neither generation path can publish an embedded account value or print it in an error.

    Args:
        tmp_path: Parent directory for the disposable definitions and requested output.
        capsys: Captures both command streams.
        with_schema: Select direct schema generation or a document-only manifest.
        numeric: Use an integer ID instead of a string.
    """
    # Exercise both supported ways to deliver the same operation.
    account = "7291042" if numeric else "entry-83Ks"
    literal = account if numeric else json.dumps(account)
    query = f"query Read {{ record(id: {literal}) }}"
    output = tmp_path / "client"
    inputs = schema_arguments(tmp_path, query) if with_schema else manifest_arguments(tmp_path, query)

    status = main(["generate", *inputs, "--output", str(output)])

    # Refusal must be actionable without exposing request data.
    assert_private_rejection(status, capsys, output, account, "variables")


def schema_arguments(directory: Path, query: str, *, definition: str = "type Query { record(id: ID!): String }") -> list[str]:
    """Write a record schema and query and return their command arguments in flag order.

    Args:
        directory: Existing temporary directory for both files.
        query: Operation text to validate against the record schema.
        definition: GraphQL schema text, defaulting to a record lookup by required ID.
    """
    # Pair the operation and its schema for direct generation.
    schema = directory / "schema.graphql"
    schema.write_text(definition)
    operations = directory / "read.graphql"
    operations.write_text(query)
    return ["--graphql-schema", str(schema), "--operations", str(operations)]


def manifest_arguments(directory: Path, query: str) -> list[str]:
    """Write an operation-only manifest and return the manifest flag and path.

    Args:
        directory: Existing temporary directory for the manifest.
        query: Named operation to associate with the synthetic endpoint.
    """
    # Link the service to the supplied operation without a schema.
    document = Artifact.create("read.graphql", "graphql-operations", query, "external")
    service = Service.create("graphql", "https://example.test/graphql", operations=(document.id,))
    manifest = directory / "manifest.json"
    write_manifest(Manifest.create((document,), (service,)), manifest)
    return ["--manifest", str(manifest)]


def assert_private_rejection(
    status: int, capsys: pytest.CaptureFixture[str], output: Path, sample: str, guidance: str, *, encoded_sample: str | None = None
) -> None:
    """Require a failed command, a useful private diagnostic and no published files.

    Args:
        status: Generator exit code.
        capsys: Fixture to read and clear both command streams.
        output: Requested project directory.
        sample: Synthetic value forbidden in both streams.
        guidance: Expected recovery instruction in standard error.
        encoded_sample: Additional URL spelling to exclude from both streams, absent by default.
    """
    # Avoid printing either stream if it contains the sample.
    streams = capsys.readouterr()
    samples = (sample, encoded_sample) if encoded_sample else (sample,)
    diagnostics = streams.out + streams.err
    disclosures = (value in diagnostics for value in samples)
    disclosed = any(disclosures)
    has_guidance = guidance in streams.err
    assert not disclosed, "The generator disclosed a private value in its output."
    assert status != 0, "Generation should fail for embedded private data."
    assert not output.exists(), "Rejected input must leave the output directory absent."
    assert has_guidance, f"The diagnostic must explain how to correct {guidance}."


def test_openapi_security_and_safe_defaults_survive_preparation() -> None:
    """A security scheme named like an extension and safe request defaults retain their meaning."""
    definition = record_definition()
    # Security scheme names can look like vendor extensions.
    definition["components"] = {"securitySchemes": {"x-auth": {"type": "apiKey", "in": "header", "name": "X-Auth"}}}
    definition["security"] = [{"x-auth": []}]
    operation = definition["paths"]["/record"]["get"]
    parameter = operation["parameters"][0]
    parameter["name"] = "account_status"
    parameter["schema"].update(default="safe-filter", enum=["safe-filter", "active"])
    account = "entry-54Xf"
    operation["description"] = f"Account ID: {account}"

    prepared = package_openapi(json.dumps(definition))

    # Check the security requirement as well as the referenced scheme.
    assert prepared["security"] == definition["security"], "The prepared contract must still require authentication."
    assert prepared["components"] == definition["components"], "The API key scheme changed during preparation."
    prepared_operation = prepared["paths"]["/record"]["get"]
    assert prepared_operation["parameters"] == operation["parameters"], "The account status choices or default changed."
    published = json.dumps(prepared).encode()
    assert_excludes_samples(published, (account.encode(),), "published account documentation")


def test_private_server_default_fails_before_publication(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A server credential cannot be copied or silently replaced in a generated SDK.

    Args:
        tmp_path: Parent directory of the definition and requested project.
        capsys: Both generator command streams.
    """
    definition = record_definition()
    # Removing a server variable would change the address used for requests.
    credential = "opaque-42Px"
    definition["servers"] = [{"url": "https://example.test/{token}", "variables": {"token": {"default": credential}}}]
    source = tmp_path / "definition.json"
    source.write_text(json.dumps(definition))
    output = tmp_path / "client"

    status = main(["generate", "--openapi", str(source), "--output", str(output)])

    assert_private_rejection(status, capsys, output, credential, "private defaults")


def test_graphql_schema_preserves_safe_directive_arguments() -> None:
    """Scalar documentation links and migration instructions survive a schema privacy pass."""
    # Schema directives carry documentation even though they use argument syntax.
    schema = """
    scalar Code @specifiedBy(url: "https://example.test/code")
    type Query { old: Code @deprecated(reason: "Use current instead") current: Code }
    """

    prepared = package_schema(schema)

    assert "https://example.test/code" in prepared, "The scalar documentation URL disappeared."
    assert "Use current instead" in prepared, "The deprecation reason disappeared."


@pytest.mark.parametrize("composition", ["allOf", "items", "reference", "direct"])
def test_private_parameter_constraints_follow_the_schema(composition: str) -> None:
    """Nested or shared parameter schemas cannot publish a credential as a literal.

    Args:
        composition: How the parameter points to the schema carrying the private value.
    """
    # All four placements must fail for the same privacy reason.
    definition = record_definition()
    parameter = definition["paths"]["/record"]["get"]["parameters"][0]
    parameter["name"] = "session_id" if composition == "direct" else "session_token"
    private_schema = {"type": "string", "default": "opaque-t9Z"}
    schemas = {
        "direct": private_schema,
        "reference": {"$ref": "#/components/schemas/InputValue"},
        "items": {"type": "array", "items": private_schema},
        "allOf": {"allOf": [private_schema]},
    }
    parameter["schema"] = schemas[composition]
    if composition == "reference":
        definition["components"] = {"schemas": {"InputValue": private_schema}}
    source = json.dumps(definition)

    with pytest.raises(BrowserError, match="private defaults"):
        package_openapi(source)


@pytest.mark.parametrize("with_schema", [True, False], ids=["declaration", "literal"])
def test_graphql_private_enum_names_stop_generation(tmp_path: Path, capsys: pytest.CaptureFixture[str], with_schema: bool) -> None:
    """Reject a recognizable identifier in an unused schema member or an operation literal.

    Args:
        tmp_path: Temporary parent for the inputs and requested project.
        capsys: Capture both command streams to check diagnostic privacy.
        with_schema: True for an unused declaration, False for an operation-only literal.
    """
    # Use a legal GraphQL name with the shape of a private account identifier.
    sample = PRIVATE_GRAPHQL_NAME
    inputs = enum_arguments(tmp_path, with_schema, sample)
    output = tmp_path / "client"

    status = main(["generate", *inputs, "--output", str(output)])

    # The command should identify the affected construct without printing its value.
    assert_private_rejection(status, capsys, output, sample, "enum")


def enum_arguments(directory: Path, with_schema: bool, member: str) -> list[str]:
    """Write an enum example and return CLI input flags for the selected generation path.

    Args:
        directory: Existing temporary directory for the input files.
        with_schema: True to declare the member or False to use it in a standalone operation.
        member: GraphQL enum name to exercise in exactly one location.
    """
    # Isolate the declaration from the literal by using a known public argument in schema mode.
    if not with_schema:
        return manifest_arguments(directory, f"query Read {{ record(state: {member}) }}")

    # Keep the additional member unused so the schema itself must be checked.
    definition = f"enum State {{ ACTIVE {member} }} type Query {{ record(state: State!): String }}"
    return schema_arguments(directory, "query Read { record(state: ACTIVE) }", definition=definition)


@pytest.mark.parametrize("with_schema", [True, False], ids=["declaration", "literal"])
def test_graphql_keeps_public_enum_names(tmp_path: Path, with_schema: bool) -> None:
    """Publish an ordinary state name in the schema or operation that supplied it.

    Args:
        tmp_path: Temporary parent for the inputs and generated project.
        with_schema: True for an unused declaration, False for an operation-only literal.
    """
    # Both generation paths should retain a public enum name without quoting it.
    inputs = enum_arguments(tmp_path, with_schema, "PAUSED")
    output = tmp_path / "client"

    status = main(["generate", *inputs, "--output", str(output)])

    # Verify the generated input document as well as the command result.
    assert status == 0, "A public enum name should allow generation."
    document = output / "schema.graphql" if with_schema else output / "operations" / "read.graphql"
    expected = "PAUSED" if with_schema else "state: PAUSED"
    preserved = expected in document.read_text()
    assert preserved, "Generation lost the public enum declaration or operation literal."


@pytest.mark.parametrize(
    ("operation", "field"),
    [
        pytest.param("query Read { NAME: record }", "record", id="alias"),
        pytest.param("query NAME { record }", "record", id="operation"),
        pytest.param("query Read { ...NAME } fragment NAME on Query { record }", "record", id="fragment"),
        pytest.param("query Read($NAME: String!) { record(state: $NAME) }", "record", id="variable"),
        pytest.param("query Read { NAME }", "NAME", id="field"),
    ],
)
@pytest.mark.parametrize("with_schema", [True, False], ids=["schema", "standalone"])
def test_graphql_private_operation_names_stop_generation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], operation: str, field: str, with_schema: bool
) -> None:
    """Reject identifying names in both operation generation paths before writing a client.

    Args:
        tmp_path: Temporary parent for the input files and requested project.
        capsys: Capture both command streams to check diagnostic privacy.
        operation: GraphQL document with NAME marking each use of the same identifier.
        field: Selected schema field, either record or the NAME placeholder.
        with_schema: True for direct schema generation or False for an operation-only manifest.
    """
    # Only the field case requires a corresponding schema declaration.
    sample = PRIVATE_GRAPHQL_NAME
    query = operation.replace("NAME", sample)
    selected_field = field.replace("NAME", sample)
    definition = f"type Query {{ {selected_field}(state: String): String }}"
    inputs = schema_arguments(tmp_path, query, definition=definition) if with_schema else manifest_arguments(tmp_path, query)
    output = tmp_path / "client"

    status = main(["generate", *inputs, "--output", str(output)])

    # Diagnostics must identify the problem without repeating the private spelling.
    assert_private_rejection(status, capsys, output, sample, "name")


@pytest.mark.parametrize(
    "declaration", ["type Query { record: String NAME: String }", "type Query { record: String } type NAME { status: String }"], ids=["field", "type"]
)
def test_graphql_unused_private_schema_names_stop_generation(tmp_path: Path, capsys: pytest.CaptureFixture[str], declaration: str) -> None:
    """Reject identifying schema names even when the requested operation never selects them.

    Args:
        tmp_path: Temporary parent for schema, operation and requested project.
        capsys: Capture both command streams to check diagnostic privacy.
        declaration: Schema with NAME marking an unused type or field declaration.
    """
    # A public query leaves the unused declaration as the sole identifying input.
    sample = PRIVATE_GRAPHQL_NAME
    definition = declaration.replace("NAME", sample)
    inputs = schema_arguments(tmp_path, "query Read { record }", definition=definition)
    output = tmp_path / "client"

    status = main(["generate", *inputs, "--output", str(output)])

    # Check the refusal and the absence of any generated files.
    assert_private_rejection(status, capsys, output, sample, "name")


@pytest.mark.parametrize("with_schema", [True, False], ids=["schema", "standalone"])
def test_graphql_keeps_public_executable_names(tmp_path: Path, with_schema: bool) -> None:
    """Keep ordinary operation, fragment, alias, variable and field spellings in generated documents.

    Args:
        tmp_path: Temporary parent for the inputs and generated project.
        with_schema: True for direct schema generation or False for an operation-only manifest.
    """
    # Reference a variable from a named fragment to exercise both definitions together.
    query = "query Read($state: String!) { ...Details } fragment Details on Query { currentRecord: record(state: $state) }"
    definition = "type Query { record(state: String!): String publicStatus: String }"
    inputs = schema_arguments(tmp_path, query, definition=definition) if with_schema else manifest_arguments(tmp_path, query)
    output = tmp_path / "client"

    status = main(["generate", *inputs, "--output", str(output)])

    # Check the executable spellings and the unused public declaration independently.
    assert status == 0, "Public GraphQL names should allow generation."
    document = output / "operations.graphql" if with_schema else output / "operations" / "read.graphql"
    published = document.read_text()
    for spelling in ("query Read", "$state: String!", "...Details", "fragment Details on Query", "currentRecord: record(state: $state)"):
        assert spelling in published, f"The executable document lost {spelling}."
    if with_schema:
        schema = (output / "schema.graphql").read_text()
        assert "publicStatus: String" in schema, "Generation removed the unused public field."


@pytest.mark.parametrize("identifier", [True, False], ids=["encoded-account", "encoded-label"])
def test_private_scalar_documentation_url_stops_generation(tmp_path: Path, capsys: pytest.CaptureFixture[str], identifier: bool) -> None:
    """Reject private data hidden by percent escapes in a GraphQL scalar URL.

    Args:
        tmp_path: Temporary parent for the schema, operation and requested client.
        capsys: Capture both command streams to check diagnostic privacy.
        identifier: True to encode a private identifier or False to encode the label separator.
    """
    # A private value appears only in the scalar definition, outside the public operation.
    escaped_bytes = (f"%{byte:02X}" for byte in PRIVATE_GRAPHQL_NAME.encode())
    segment = "".join(escaped_bytes) if identifier else "accountId%3Aopaque-q2Z"
    definition = f'scalar Code @specifiedBy(url: "https://example.test/{segment}") type Query {{ record: String }}'
    inputs = schema_arguments(tmp_path, "query Read { record }", definition=definition)
    output = tmp_path / "client"

    status = main(["generate", *inputs, "--output", str(output)])

    # Neither encoded nor decoded text may appear in command diagnostics.
    sample = PRIVATE_GRAPHQL_NAME if identifier else "opaque-q2Z"
    assert_private_rejection(status, capsys, output, sample, "scalar documentation URLs", encoded_sample=segment)
