"""Public signatures retain the upstream association between query names and values."""

import importlib
import json
import sys
import tomllib
from pathlib import Path

import pytest

from website_client.generation import generate_openapi_client


def test_two_query_parameters_keep_their_wire_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A public method preserves both query wire names despite required-argument reordering.

    Args:
        tmp_path: Temporary destination for the generated OpenAPI project.
        monkeypatch: Imports the generated client and intercepts its read before transport.
    """
    definition_path = Path(__file__).resolve().parents[1] / "fixtures/query-parameter-order.openapi.json"
    output = tmp_path / "client"

    generate_openapi_client(output, "query-record-client", definition_path.read_text(), website="https://example.com")
    monkeypatch.syspath_prepend(str(output))
    client_module = importlib.import_module("query_record_client")
    captured_arguments: dict[str, str | int] = {}

    def execute(_client: object, operation_name: str, arguments: dict[str, str | int]) -> str:
        """Record the outgoing wire arguments for comparison with the Python call.

        Args:
            _client: Generated client, unused by the stub.
            operation_name: Generated method's internal operation name.
            arguments: Values passed to the upstream request builder.
        """
        captured_arguments.update(arguments)
        return operation_name

    monkeypatch.setattr(client_module.Client, "_execute", execute)
    actual_operation_name = client_module.Client().get_record(a_first=7, z_last="second")
    upstream_operation = importlib.import_module("query_record_client.api.default.get_record")
    request_arguments = upstream_operation._get_kwargs(**captured_arguments)

    readme = (output / "README.md").read_text()
    metadata = tomllib.loads((output / "pyproject.toml").read_text())["tool"]["poetry"]
    method = client_module.Client.get_record
    method_help = method.__doc__
    inventory = json.loads((output / "query_record_client/_public.json").read_text())
    actual_parameter_names = {parameter["wire"]: parameter["python"] for parameter in inventory["operations"]["get_record"]["parameters"]}
    expected_parameter_names = {"z-last": "z_last", "a-first": "a_first"}
    expected_query = {"z-last": "second", "a-first": 7}

    assert "\nquery-record-client login\n" in readme
    assert "query-record-client login --url" not in readme
    assert "query-record-client get-record" in readme
    assert metadata["scripts"] == {"query-record-client": "query_record_client.public_cli:entrypoint"}
    assert metadata["dependencies"]["filelock"] == ">=3.20,<4"
    assert metadata["dependencies"]["platformdirs"] == ">=4,<5"
    assert "GET /record" in method_help
    assert method.__annotations__["return"].__name__ in method_help
    assert actual_operation_name == "get_record"
    assert request_arguments["params"] == expected_query
    assert actual_parameter_names == expected_parameter_names
    for module_name in list(sys.modules):
        if module_name.startswith("query_record_client"):
            sys.modules.pop(module_name)


def test_browser_inferred_read_uses_a_route_name_without_replacing_the_sdk(tmp_path: Path) -> None:
    """Keep hashed inferred SDK names while exposing the same route-based read as one-step login.

    Args:
        tmp_path: Temporary destination for the generated OpenAPI project.
    """
    definition_path = Path(__file__).resolve().parents[1] / "fixtures/query-parameter-order.openapi.json"
    definition = json.loads(definition_path.read_text())
    definition["x-discovery-inferred"] = True
    definition["paths"]["/record"]["get"]["operationId"] = "get_08fe45ae3d90"
    output = tmp_path / "client"
    website = "https://app.example.test/sign-in"
    base = "https://api.example.test/v1"

    generate_openapi_client(output, "captured-record-client", json.dumps(definition), website=website, api_base_url=base)

    metadata = json.loads((output / "captured_record_client/_public.json").read_text())
    assert metadata["website"] == website
    assert metadata["apiBaseUrl"] == base
    assert set(metadata["operations"]) == {"get_record"}
    assert metadata["operations"]["get_record"]["module"] == "captured_record_client.api.default.get_08fe45ae3d90"


@pytest.mark.parametrize("operation_id", ["getRecord", None])
def test_published_read_keeps_the_generated_sdk_method_name(tmp_path: Path, operation_id: str | None) -> None:
    """Match a published read to its SDK endpoint even when the operation ID changes or is omitted.

    Args:
        tmp_path: Temporary destination for the generated OpenAPI project.
        operation_id: Published OpenAPI operation ID, or None to omit the field.
    """
    definition_path = Path(__file__).resolve().parents[1] / "fixtures/query-parameter-order.openapi.json"
    definition = json.loads(definition_path.read_text())
    operation = definition["paths"]["/record"]["get"]
    if operation_id is None:
        operation.pop("operationId")
    else:
        operation["operationId"] = operation_id
    output = tmp_path / "client"
    website = "https://app.example.test/sign-in"
    base = "https://api.example.test/v1"

    generate_openapi_client(output, "published-record-client", json.dumps(definition), website=website, api_base_url=base)

    module = output / "published_record_client"
    upstream = json.loads((module / "_operations.json").read_text())
    metadata = json.loads((module / "_public.json").read_text())
    assert set(upstream) == set(metadata["operations"])
    assert metadata["operations"]["get_record"]["module"] == "published_record_client.api.default.get_record"
