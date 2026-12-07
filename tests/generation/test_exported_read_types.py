"""Check the Python signatures and help a generated client exposes to its callers."""

import importlib
import inspect
import json
from pathlib import Path
from typing import get_args, get_origin, get_type_hints

import httpx
import pytest

from website_client.discovery_manifest import write_manifest
from website_client.discovery_manifest.records import Artifact, Manifest, Service
from website_client.generation import generate_openapi_client
from website_client.pipeline import generate_from_manifest

WEBSITE = "https://portal.example.test/dashboard"
ENDPOINT = "https://records.example.test/graphql"
GRAPHQL_QUERY = """query FindRecord($recordId: ID!, $label: String, $limit: Int! = 3) {
  record(id: $recordId, label: $label, limit: $limit) { id }
}
"""


def test_openapi_saved_read_keeps_published_parameter_help_and_response_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, website_url: str = WEBSITE
) -> None:
    """The exported REST read describes the two query arguments and returns its SDK model.

    Args:
        tmp_path: Temporary destination for the generated REST project.
        monkeypatch: Makes the generated package importable for the duration of the test.
        website_url: Recorded sign-in URL of the synthetic website.
    """
    definition_path = Path(__file__).resolve().parents[1] / "fixtures/query-parameter-order.openapi.json"
    definition = json.loads(definition_path.read_text())
    record_operation = definition["paths"]["/record"]["get"]
    optional_parameter, required_parameter = record_operation["parameters"]
    optional_description = "Filter records using this label."
    required_description = "Select the collection by its numeric identifier."
    optional_parameter["description"] = optional_description
    required_parameter["description"] = required_description
    response_content = record_operation["responses"]["200"]["content"]["application/json"]
    # A published response model can share the SDK's omission type name.
    response_schema = response_content["schema"]
    definition["components"] = {
        "schemas": {
            "Unset": response_schema,
            "UnsetModel": {"type": "object", "properties": {"status": {"type": "string"}}},
        },
    }
    response_content["schema"] = {"$ref": "#/components/schemas/Unset"}
    output = tmp_path / "generated"

    generate_openapi_client(output, "rest-typing-client", json.dumps(definition), website=website_url)

    monkeypatch.syspath_prepend(str(output))
    client = importlib.import_module("rest_typing_client").Client
    constructor_hints = get_type_hints(client.__init__)
    constructor_help = inspect.getdoc(client.__init__)
    method = client.get_record
    hints = get_type_hints(method)
    signature = inspect.signature(method)
    help_text = inspect.getdoc(method)
    sdk_method = importlib.import_module("rest_typing_client.api.default.get_record").sync_detailed
    expected_response = get_args(get_type_hints(sdk_method)["return"])[0]

    assert type(None) in get_args(constructor_hints["profile"])
    assert constructor_hints["return"] is type(None)
    assert constructor_help is not None
    assert "profile: Private saved-session directory." in constructor_help

    assert help_text is not None
    assert "z_last" in help_text and optional_description in help_text
    assert "a_first" in help_text and required_description in help_text
    assert hints["return"] == expected_response
    omitted_argument = signature.parameters["z_last"].default
    assert expected_response is not type(omitted_argument)
    parsed_record = expected_response.from_dict({"id": "7"})
    assert parsed_record.to_dict() == {"id": "7"}
    assert hints["a_first"] is int
    assert signature.parameters["a_first"].default is inspect.Parameter.empty
    assert_omittable_type(signature, hints, "z_last", {str})


@pytest.fixture(scope="module")
def graphql_project(tmp_path_factory: pytest.TempPathFactory, *, api_endpoint: str = ENDPOINT, graphql_query: str = GRAPHQL_QUERY) -> Path:
    """Generate from a GraphQL query with no schema or field descriptions.

    Args:
        tmp_path_factory: Creates the workspace shared by the GraphQL typing tests.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
        graphql_query: GraphQL query recorded by the fixture.
    """
    document = Artifact.create("records.graphql", "graphql-operations", graphql_query, "external")
    target = Service.create("graphql", api_endpoint, operations=(document.id,))
    workspace = tmp_path_factory.mktemp("operation-document-typing")
    manifest = workspace / "manifest.json"
    write_manifest(Manifest.create((document,), (target,)), manifest)
    output = workspace / "generated"
    generate_from_manifest(manifest, output, "graphql-typing-client")
    return output


def test_operation_document_read_types_distinguish_omission_and_null(graphql_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The exported GraphQL read describes accepted IDs, null and server defaults.

    Args:
        graphql_project: Generated operation-document client project with no server schema.
        monkeypatch: Makes the generated package importable for the duration of the test.
    """
    monkeypatch.syspath_prepend(str(graphql_project))
    client = importlib.import_module("graphql_typing_client").Client
    method = client.find_record
    hints = get_type_hints(method)
    signature = inspect.signature(method)
    help_text = inspect.getdoc(method)

    id_types = set(get_args(hints["recordId"]))
    assert {str, int} <= id_types
    assert type(None) not in id_types
    assert signature.parameters["recordId"].default is inspect.Parameter.empty
    assert_omittable_type(signature, hints, "label", {str, type(None)})
    assert_omittable_type(signature, hints, "limit", {int})
    assert get_origin(hints["return"]) is dict
    assert get_args(hints["return"])[0] is str
    assert help_text is not None
    assert "$recordId: ID!" in help_text
    assert "$label: String" in help_text
    assert "$limit: Int!" in help_text
    assert "dictionary" in help_text


def test_operation_document_read_sends_explicit_null_only_when_supplied(
    graphql_project: Path, monkeypatch: pytest.MonkeyPatch, *, api_endpoint: str = ENDPOINT
) -> None:
    """Omitting nullable and defaulted arguments leaves them out of the GraphQL request.

    Args:
        graphql_project: Generated operation-document client project with no server schema.
        monkeypatch: Makes the generated package importable for the duration of the test.
        api_endpoint: Recorded HTTPS endpoint in the synthetic client.
    """
    monkeypatch.syspath_prepend(str(graphql_project))
    client = importlib.import_module("graphql_typing_client").Client
    submitted_variables: list[dict[str, str | int | None]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the submitted variables and return a synthetic successful response.

        Args:
            request: HTTP request emitted by the generated GraphQL client.
        """
        submitted_variables.append(json.loads(request.content)["variables"])
        return httpx.Response(200, json={"data": {"record": {"id": "7"}}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with client(api_endpoint, http_client=http) as reader:
            without_label = reader.find_record(recordId=7)
            with_null_label = reader.find_record(recordId="7", label=None)

    expected_record = {"record": {"id": "7"}}
    expected_variables = [{"recordId": 7}, {"recordId": "7", "label": None}]
    assert without_label == expected_record
    assert with_null_label == expected_record
    assert submitted_variables == expected_variables


def test_operation_document_package_includes_inline_typing_marker(graphql_project: Path) -> None:
    """Advertise inline type information inside the GraphQL client package.

    Args:
        graphql_project: Generated operation-document client project with no server schema.
    """
    typing_marker = graphql_project / "graphql_typing_client" / "py.typed"

    assert typing_marker.is_file()


def assert_omittable_type(signature: inspect.Signature, hints: dict[str, object], argument: str, supplied_types: set[type]) -> None:
    """Check the argument type distinguishes its omitted default from supplied values.

    Args:
        signature: Signature of the exported client method.
        hints: Resolved annotations of the exported client method.
        argument: Python name of the omittable argument.
        supplied_types: Types a caller can explicitly supply, excluding the omission sentinel.
    """
    omitted = signature.parameters[argument].default
    expected_types = supplied_types | {type(omitted)}
    declared_types = set(get_args(hints[argument]))

    assert omitted is not inspect.Parameter.empty
    assert type(omitted) is not object
    assert declared_types == expected_types
