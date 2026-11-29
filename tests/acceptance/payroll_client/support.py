"""Run installed calls and compare their actual requests with independent backend records."""

import json
import os
import subprocess

REST_OPERATIONS = {
    "Expenses": ("GET", "/api/expenses"),
    "Expense": ("GET", "/api/expenses/"),
    "Paystubs": ("GET", "/api/paystubs"),
    "PaystubDownload": ("GET", "/api/paystubs/"),
    "AuthorizeExpense": ("POST", "/api/expense-authorizations"),
    "SubmitExpense": ("POST", "/api/expenses"),
}


def operation_for(application, name):
    """Require a delivered operation before testing its behavior, including negative writes."""
    assert not application.failure, application.failure
    if application.site.protocol == "graphql":
        operation = application.operations.get(name)
    else:
        method, path = REST_OPERATIONS[name]
        matches = [
            value for key, value in application.operations.items() if key == method + " " + path or (path.endswith("/") and key.startswith(method + " " + path))
        ]
        assert len(matches) <= 1, f"Generated {name} has ambiguous operation choices"
        operation = matches[0] if matches else None
    assert operation is not None, f"Generated client has no {name} operation after live browser capture"
    return operation


def call(application, interface, headers, name, arguments=None, *, confirmed=False, output=None, expect_success=True):
    """Execute only installed generated interfaces, with temporary credentials passed through standard input."""
    operation = operation_for(application, name)
    arguments = dict(arguments or {})
    is_http = operation["kind"] == "openapi"
    if is_http:
        if name in {"Expense", "PaystubDownload"}:
            parameters = [item for item in operation["parameters"] if item.get("in") == "path"]
            assert len(parameters) == 1, f"Generated {name} does not expose a caller-selected ID"
            arguments = {parameters[0]["name"].replace("-", "_"): arguments["id"]}
        if name in {"AuthorizeExpense", "SubmitExpense"}:
            arguments = {"body": arguments}
    working_directory = application.root / "outside-source"
    input_path = working_directory / "input.json"
    url = application.site.url.rsplit("/", 1)[0] + ("" if is_http else "/graphql")
    if interface == "python":
        input_path.write_text(
            json.dumps({"operation": operation, "arguments": arguments, "url": url, "confirmed": confirmed, "output": str(output) if output else None})
        )
        command = [str(application.python), "-I", str(working_directory / "consume.py"), str(input_path)]
    else:
        input_path.write_text(json.dumps(arguments))
        cli = application.cli.parent / operation["package"].replace("_", "-")
        command = [str(cli), operation["name"], "--url", url, "--input", str(input_path), "--headers-stdin"]
        if confirmed:
            command += ["--confirm-write", operation["name"]]
        if output:
            command += ["--output", str(output)]
    environment = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
    result = subprocess.run(command, cwd=working_directory, env=environment, input=json.dumps(headers), capture_output=True, text=True, timeout=30)
    if not expect_success:
        return result
    assert result.returncode == 0, f"Installed {interface} {name}: " + result.stdout + result.stderr
    if output:
        assert output.is_file(), f"Installed {interface} did not write the selected PDF"
        return output.read_bytes()
    value = json.loads(result.stdout)
    if not is_http:
        field = name[0].lower() + name[1:]
        return value[field]
    return value


def assert_requests(application, offset, operations):
    """Require exact authenticated backend attempts and reject hidden retries or extra writes."""
    actual = application.site.snapshot()["requests"][offset:]
    assert [item["operation"] for item in actual] == operations
    assert all(item["authenticated"] for item in actual)
    assert all(200 <= item["status"] < 300 for item in actual)
    return actual
