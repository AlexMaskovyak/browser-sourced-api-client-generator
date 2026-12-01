"""Public signatures retain the upstream association between query names and values."""

import importlib
import json
import sys
import tomllib
from pathlib import Path

from website_client.generation import generate_openapi_client


def test_two_query_parameters_keep_their_wire_names(tmp_path, monkeypatch):
    """A public method preserves both query wire names despite required-argument reordering."""
    definition_path = Path(__file__).resolve().parents[1] / "fixtures/query-parameter-order.openapi.json"
    output = tmp_path / "client"
    generate_openapi_client(
        output,
        "query-record-client",
        definition_path.read_text(),
        website="https://example.com",
    )
    readme = (output / "README.md").read_text()
    assert "\nquery-record-client login\n" in readme
    assert "query-record-client login --url" not in readme
    assert "query-record-client get-record" in readme
    metadata = tomllib.loads((output / "pyproject.toml").read_text())["tool"]["poetry"]
    assert metadata["scripts"] == {"query-record-client": "query_record_client.public_cli:entrypoint"}
    assert metadata["dependencies"]["filelock"] == ">=3.20,<4"
    assert metadata["dependencies"]["platformdirs"] == ">=4,<5"
    monkeypatch.syspath_prepend(str(output))
    client_module = importlib.import_module("query_record_client")
    method_help = client_module.Client.get_record.__doc__
    assert "GET /record" in method_help
    assert client_module.Client.get_record.__annotations__["return"].__name__ in method_help
    captured_arguments = {}

    def execute(self, operation_name, arguments):
        """Record the outgoing wire arguments so the test can compare them with the Python call."""
        captured_arguments.update(arguments)
        return operation_name

    monkeypatch.setattr(client_module.Client, "_execute", execute)
    actual_operation_name = client_module.Client().get_record(a_first=7, z_last="second")

    assert actual_operation_name == "get_record"
    upstream_operation = importlib.import_module("query_record_client.api.default.get_record")
    request_arguments = upstream_operation._get_kwargs(**captured_arguments)
    assert request_arguments["params"] == {"z-last": "second", "a-first": 7}
    inventory = json.loads((output / "query_record_client/_public.json").read_text())
    actual_parameter_names = {parameter["wire"]: parameter["python"] for parameter in inventory["operations"]["get_record"]["parameters"]}
    expected_parameter_names = {"z-last": "z_last", "a-first": "a_first"}
    assert actual_parameter_names == expected_parameter_names
    for module_name in list(sys.modules):
        if module_name.startswith("query_record_client"):
            sys.modules.pop(module_name)
