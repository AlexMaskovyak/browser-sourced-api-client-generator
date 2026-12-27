"""Public signatures retain the upstream association between query names and values."""

import importlib
import json
import re
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from tests.support.package_privacy import assert_project_excludes_samples, record_definition
from website_client.generation import generate_openapi_client


@pytest.fixture
def boolean_record_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ModuleType, Mock]]:
    """Generate the saved-session CLI for a REST read with an optional boolean query argument.

    Args:
        tmp_path: Temporary destination for the generated OpenAPI project.
        monkeypatch: Imports the generated package and replaces its read with a request spy.

    Yields:
        The generated CLI module and the spy that records arguments at the read boundary.
    """
    definition_path = Path(__file__).resolve().parents[1] / "fixtures/query-parameter-order.openapi.json"
    definition = json.loads(definition_path.read_text())
    archived_filter = {"name": "include-archived", "in": "query", "schema": {"type": "boolean"}}
    definition["paths"]["/record"]["get"]["parameters"] = [archived_filter]
    output = tmp_path / "client"
    generate_openapi_client(output, "boolean-record-client", json.dumps(definition), website="https://example.test")

    monkeypatch.syspath_prepend(str(output))
    client = importlib.import_module("boolean_record_client")
    cli = importlib.import_module("boolean_record_client.public_cli")
    read = Mock(return_value={"subject": "Current record"})
    monkeypatch.setattr(client.Client, "get_record", read)
    yield cli, read

    for module_name in tuple(sys.modules):
        if module_name == "boolean_record_client" or module_name.startswith("boolean_record_client."):
            del sys.modules[module_name]


def test_saved_rest_cli_converts_explicit_booleans_and_preserves_omission(boolean_record_cli: tuple[ModuleType, Mock]) -> None:
    """The generated CLI passes actual booleans to the read or leaves the argument absent.

    Args:
        boolean_record_cli: Generated CLI and spy for the saved-session read.
    """
    cli, read = boolean_record_cli
    for value, expected in [("t", True), ("F", False), ("TrUe", True), ("fAlSe", False)]:
        read.reset_mock()
        status = cli.main(["get-record", "--include-archived", value])

        assert status == 0, f"The saved-session read must accept --include-archived {value}, but exited with status {status}."
        assert read.call_count == 1, f"--include-archived {value} must call the saved read exactly once."
        actual = read.call_args.kwargs.get("include_archived")
        assert actual is expected, f"--include-archived {value} must pass {expected!r} as a boolean, got {actual!r}."

    read.reset_mock()
    status = cli.main(["get-record"])

    assert status == 0, f"Omitting --include-archived must allow the read, but it exited with status {status}."
    read.assert_called_once_with()


def test_saved_rest_cli_rejects_invalid_booleans_and_shows_choices(boolean_record_cli: tuple[ModuleType, Mock], capsys: pytest.CaptureFixture[str]) -> None:
    """Invalid boolean values fail before the read and command help lists the accepted spellings.

    Args:
        boolean_record_cli: Generated CLI and spy for the saved-session read.
        capsys: Captures argparse's error output and command help.
    """
    cli, read = boolean_record_cli
    for value in ["tru", "foo", "yes", "0", " true", ""]:
        with pytest.raises(SystemExit) as rejected:
            cli.main(["get-record", "--include-archived", value])

        assert rejected.value.code == 2, f"--include-archived {value!r} must exit with argparse status 2."
        assert "--include-archived" in capsys.readouterr().err, "The error must identify the rejected boolean flag."
        read.assert_not_called()

    with pytest.raises(SystemExit) as help_exit:
        cli.main(["get-record", "--help"])
    help_text = capsys.readouterr().out
    help_words = set(re.findall(r"\b[a-z]+\b", help_text.lower()))

    assert help_exit.value.code == 0, "The saved-session read must provide command help."
    assert "--include-archived" in help_text, "Command help must include the boolean flag."
    assert {"true", "false", "t", "f"} <= help_words, f"Command help must list true, false, t and f. Got {help_text!r}."
    read.assert_not_called()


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


def test_public_metadata_omits_private_annotations_and_preserves_wire_names(tmp_path: Path) -> None:
    """Parameter and schema descriptions share the package privacy check without losing field names.

    Args:
        tmp_path: Parent for the generated SDK and its public command metadata.
    """
    # Place samples in both sources of parameter help and in response metadata.
    definition = record_definition()
    operation = definition["paths"]["/record"]["get"]
    optional, required = operation["parameters"]
    credential = "opaque-7Zm9"
    account = "entry-38Ux"
    samples = (credential.encode(), account.encode())
    optional["description"] = f"Set session_token={credential}"
    required["schema"]["description"] = f"Account: {account}"

    # These wire names are also annotation keywords. Only their values are private.
    expected_fields = {"example", "examples", "description", "default", "token", "x-label"}
    expected_arguments = {"z-last": "z_last", "a-first": "a_first"}
    response = operation["responses"]["200"]["content"]["application/json"]["schema"]
    response["properties"] = {name: {"type": "string", "example": account} for name in sorted(expected_fields)}
    response["x-samples"] = [{"subject": account}]
    output = tmp_path / "client"

    # Generate the saved-session interface that copies parameter help into Python and JSON.
    generate_openapi_client(output, "record-client", json.dumps(definition), website="https://example.test")

    # Check every generated file before comparing the published names.
    assert_project_excludes_samples(output, samples)
    published = json.loads((output / "openapi.json").read_text())
    published_read = published["paths"]["/record"]["get"]
    schema = published_read["responses"]["200"]["content"]["application/json"]["schema"]
    actual_fields = set(schema["properties"])
    assert actual_fields == expected_fields, "Preparing the response changed field names that resemble annotations."

    # Both command metadata and Python arguments must retain the original query names.
    inventory = json.loads((output / "record_client/_public.json").read_text())
    parameters = inventory["operations"]["get_record"]["parameters"]
    actual_arguments = {parameter["wire"]: parameter["python"] for parameter in parameters}
    assert actual_arguments == expected_arguments, "The public client mapped the query fields to different Python arguments."
