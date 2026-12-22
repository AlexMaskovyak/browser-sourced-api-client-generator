"""Check definition-derived GraphQL package contents and generation diagnostics."""

import hashlib
import json
from pathlib import Path

import pytest

from website_client.browser import BrowserError
from website_client.cli import main
from website_client.discovery_manifest import write_manifest
from website_client.discovery_manifest.records import Artifact, Manifest, Service
from website_client.generation import generate
from website_client.package_privacy import package_openapi, package_schema


def test_schema_descriptions_keep_safe_help_and_original_digest(tmp_path: Path) -> None:
    """The schema and SDK omit a credential but keep useful field documentation.

    Args:
        tmp_path: Disposable schema, query and generated package directory.
    """
    credential = "session-6Dej"
    safe_help = "Return the current record."
    schema = tmp_path / "schema.graphql"
    schema.write_text(f'"Bearer {credential}" type Query {{ "{safe_help}" record: String! }}')
    operations = tmp_path / "read.graphql"
    operations.write_text(f"query Read {{ record }} # {credential}")
    output = tmp_path / "client"

    report = generate(output, schema=schema, operations=operations)

    assert report["definitionSha256"] == hashlib.sha256(schema.read_bytes()).hexdigest()
    assert report["operationsSha256"] == hashlib.sha256(operations.read_bytes()).hexdigest()
    documented = safe_help in (output / "schema.graphql").read_text()
    assert documented, "The published schema lost its safe field documentation."
    for path in output.rglob("*"):
        if path.is_file():
            leaked = credential.encode() in path.read_bytes()
            assert not leaked, f"Private GraphQL text in {path.relative_to(output)}"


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
    account = "7291042" if numeric else "entry-83Ks"
    literal = account if numeric else json.dumps(account)
    query = f"query Read {{ record(id: {literal}) }}"
    output = tmp_path / "client"
    if with_schema:
        schema = tmp_path / "schema.graphql"
        schema.write_text("type Query { record(id: ID!): String }")
        operations = tmp_path / "read.graphql"
        operations.write_text(query)
        inputs = ["--graphql-schema", str(schema), "--operations", str(operations)]
    else:
        document = Artifact.create("read.graphql", "graphql-operations", query, "external")
        service = Service.create("graphql", "https://example.test/graphql", operations=(document.id,))
        manifest = tmp_path / "manifest.json"
        write_manifest(Manifest.create((document,), (service,)), manifest)
        inputs = ["--manifest", str(manifest)]

    status = main(["generate", *inputs, "--output", str(output)])

    streams = capsys.readouterr()
    leaked = account in streams.out + streams.err
    assert not leaked, "Generation printed an embedded account value."
    assert status != 0 and not output.exists()
    assert "variables" in streams.err


def test_openapi_security_and_safe_defaults_survive_preparation() -> None:
    """A security scheme named like an extension and safe request defaults retain their meaning."""
    definition_path = Path(__file__).resolve().parents[1] / "fixtures/query-parameter-order.openapi.json"
    definition = json.loads(definition_path.read_text())
    definition["components"] = {"securitySchemes": {"x-auth": {"type": "apiKey", "in": "header", "name": "X-Auth"}}}
    definition["security"] = [{"x-auth": []}]
    operation = definition["paths"]["/record"]["get"]
    operation["parameters"][0]["schema"]["default"] = "safe-filter"
    operation["parameters"][0]["name"] = "account_status"
    operation["parameters"][0]["schema"]["enum"] = ["safe-filter", "active"]
    operation["description"] = "Account ID: entry-54Xf"

    prepared = package_openapi(json.dumps(definition))

    assert prepared["security"] == definition["security"]
    assert prepared["components"] == definition["components"]
    prepared_operation = prepared["paths"]["/record"]["get"]
    assert prepared_operation["parameters"] == operation["parameters"]
    retained = operation["description"] in json.dumps(prepared)
    assert not retained, "A labeled account identifier survived in package documentation."


def test_private_server_default_fails_before_publication(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A server credential cannot be copied or silently replaced in a generated SDK.

    Args:
        tmp_path: Parent directory of the definition and requested project.
        capsys: Both generator command streams.
    """
    definition_path = Path(__file__).resolve().parents[1] / "fixtures/query-parameter-order.openapi.json"
    definition = json.loads(definition_path.read_text())
    credential = "opaque-42Px"
    definition["servers"] = [{"url": "https://example.test/{token}", "variables": {"token": {"default": credential}}}]
    source = tmp_path / "definition.json"
    source.write_text(json.dumps(definition))
    output = tmp_path / "client"

    status = main(["generate", "--openapi", str(source), "--output", str(output)])

    streams = capsys.readouterr()
    leaked = credential in streams.out + streams.err
    assert not leaked, "Server credential reached a generator diagnostic."
    assert status != 0 and not output.exists()
    assert "private defaults" in streams.err


def test_graphql_schema_preserves_safe_directive_arguments() -> None:
    """Scalar documentation links and migration instructions survive a schema privacy pass."""
    schema = """
    scalar Code @specifiedBy(url: "https://example.test/code")
    type Query { old: Code @deprecated(reason: "Use current instead") current: Code }
    """

    prepared = package_schema(schema)

    assert "https://example.test/code" in prepared
    assert "Use current instead" in prepared


@pytest.mark.parametrize("composition", ["allOf", "items", "reference", "direct"])
def test_private_parameter_constraints_follow_the_schema(composition: str) -> None:
    """Nested or shared parameter schemas cannot publish a credential as a literal.

    Args:
        composition: How the parameter points to the schema carrying the private value.
    """
    definition_path = Path(__file__).resolve().parents[1] / "fixtures/query-parameter-order.openapi.json"
    definition = json.loads(definition_path.read_text())
    parameter = definition["paths"]["/record"]["get"]["parameters"][0]
    parameter["name"] = "session_id" if composition == "direct" else "session_token"
    private_schema = {"type": "string", "default": "opaque-t9Z"}
    if composition == "direct":
        parameter["schema"] = private_schema
    elif composition == "reference":
        definition["components"] = {"schemas": {"InputValue": private_schema}}
        parameter["schema"] = {"$ref": "#/components/schemas/InputValue"}
    elif composition == "items":
        parameter["schema"] = {"type": "array", "items": private_schema}
    else:
        parameter["schema"] = {"allOf": [private_schema]}

    with pytest.raises(BrowserError, match="private defaults"):
        package_openapi(json.dumps(definition))
