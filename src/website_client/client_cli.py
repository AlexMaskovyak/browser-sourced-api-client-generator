"""Standalone command wrapper copied into generated packages."""

import argparse
import importlib
import inspect
import json
import os
import sys
import types
import typing
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

BYTES_PER_KIBIBYTE = 1024
BYTES_PER_MEBIBYTE = 1024 * BYTES_PER_KIBIBYTE
# Bound user-controlled files and credential streams before model validation
# or browser startup. Credentials have a smaller budget than endpoint inputs.
MAX_INPUT_JSON_BYTES = BYTES_PER_MEBIBYTE
MAX_RUNTIME_HEADERS_BYTES = 64 * BYTES_PER_KIBIBYTE
PRIVATE_FILE_MODE = 0o600
FIRST_NON_SUCCESS_HTTP_STATUS = 300
CANCELLED_EXIT_CODE = 130

# These parameters belong to the generated client, not the user's JSON payload.
CLIENT_ARGUMENT_NAMES = {"self", "client"}
VARIADIC_PARAMETER_KINDS = {
    inspect.Parameter.VAR_KEYWORD,
    inspect.Parameter.VAR_POSITIONAL,
}
SAFE_INPUT_ERROR_PREFIXES = (
    "This write requires",
    "Use HTTPS",
    "Output already exists",
    "Input exceeds",
    "Input must",
    "Headers exceed",
    "Invalid runtime",
    "Input has unknown",
    "A required input is missing",
    "Browser handoff",
    "Browser login",
    "Browser options",
)


@dataclass
class RequestState:
    """Track whether an endpoint method started so failure messages preserve uncertainty."""

    started: bool = False


def convert(value, annotation):
    """Convert JSON into the explicit Python type accepted by an upstream SDK method.

    Support scalars, unions, enums and the upstream model adapters. Reject unsupported
    types instead of coercing arbitrary input or introducing a competing schema."""
    if annotation in {typing.Any, inspect.Parameter.empty}:
        return value
    base = typing.get_origin(annotation)
    if base in {typing.Union, types.UnionType}:
        for member in typing.get_args(annotation):
            try:
                return convert(value, member)
            except (TypeError, ValueError, KeyError):
                pass
        raise ValueError("Input does not match its declared type")
    if annotation is type(None):
        if value is not None:
            raise ValueError()
        return None
    if base is list:
        if not isinstance(value, list):
            raise ValueError()
        return [convert(item, typing.get_args(annotation)[0]) for item in value]
    if base is dict:
        if not isinstance(value, dict):
            raise ValueError()
        return value
    if base is typing.Literal:
        if value not in typing.get_args(annotation):
            raise ValueError()
        return value
    if annotation in {date, datetime}:
        if not isinstance(value, str):
            raise ValueError()
        return annotation.fromisoformat(value)
    if annotation in {str, int, float, bool}:
        if type(value) is not annotation and not (annotation is float and type(value) is int):
            raise ValueError()
        return value
    if inspect.isclass(annotation) and issubclass(annotation, Enum):
        return annotation(value)
    if hasattr(annotation, "model_validate"):
        return annotation.model_validate(value)
    if hasattr(annotation, "from_dict") and isinstance(value, dict):
        return annotation.from_dict(value)
    raise ValueError("Unsupported input type; use the generated Python API")


def serialize(value):
    """Convert supported SDK models, dates and enums into JSON-compatible values."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", by_alias=True)
    if hasattr(value, "to_dict"):
        return serialize(value.to_dict())
    if isinstance(value, Enum):
        return serialize(value.value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: serialize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [serialize(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError("Use the generated Python API for this response type")


def load_operation_function(operation):
    """Use the upstream generated method as the only request builder."""
    if operation["kind"] == "openapi":
        module = importlib.import_module(operation["module"])
        return module.sync_detailed
    client_class = importlib.import_module(__package__ + ".client").Client
    return getattr(client_class, operation["method"])


def input_parameters(function):
    """Select only explicit endpoint inputs, excluding client and catch-all args."""
    return {
        name: parameter
        for name, parameter in inspect.signature(function).parameters.items()
        if name not in CLIENT_ARGUMENT_NAMES and parameter.kind not in VARIADIC_PARAMETER_KINDS
    }


def describe_inputs(function):
    """Describe required and optional parameters from a schema-backed SDK signature."""
    hints = typing.get_type_hints(function)
    descriptions = []
    for name, parameter in input_parameters(function).items():
        required = parameter.default is inspect.Parameter.empty
        requirement = "required" if required else "optional"
        descriptions.append(f"{name}: {hints.get(name, 'JSON')} ({requirement})")
    return "; ".join(descriptions) or "none"


def describe_operation_inputs(operation, function):
    """Describe captured GraphQL variable types when Python annotations are only Any."""
    if operation["kind"] != "graphql-operation":
        return describe_inputs(function)
    return (
        "; ".join(
            item["parameter"] + ": " + item["type"] + (" (required)" if item["required"] else " (optional; omitted unless supplied)")
            for item in operation["variables"]
        )
        or "none"
    )


def add_operation_arguments(command, operation):
    """Add runtime input, authentication, output and write-confirmation flags."""
    command.add_argument(
        "--url",
        required=True,
        help="Service base URL for OpenAPI; exact endpoint URL for GraphQL.",
    )
    command.add_argument("--input", help="JSON object file containing the input fields shown below.")
    command.add_argument(
        "--headers-stdin",
        action="store_true",
        help=("Read temporary header values as a JSON object from standard input, " f"up to {MAX_RUNTIME_HEADERS_BYTES // BYTES_PER_KIBIBYTE} KiB."),
    )
    command.add_argument(
        "--login",
        action="store_true",
        help=(
            "Open Chrome, complete sign-in, then let the client run this read automatically."
            if operation.get("browserReadPages")
            else "Open a temporary browser, sign in, then press Enter to run this endpoint through that session."
        ),
    )
    command.add_argument(
        "--login-url",
        help="Application URL for --browser-handoff, or sign-in URL for --login when it differs from --url.",
    )
    command.add_argument(
        "--browser-handoff",
        action="store_true",
        help="Use an existing signed-in Chrome tab, then read over HTTPS from Python. Requires --login-url and --profile.",
    )
    command.add_argument(
        "--profile",
        help="Absolute Chrome user-data directory for --browser-handoff. Use the parent of Profile Path from chrome://version.",
    )
    command.add_argument(
        "--browser",
        choices=["chrome", "chromium"],
        help="Login browser (default chrome); requires --login.",
    )
    command.add_argument(
        "--browser-path",
        help="Absolute path to the login browser executable; requires --login.",
    )
    command.add_argument(
        "--session-header",
        action="append",
        default=[],
        help=("Additional header name to observe during login; its value stays " "in memory. Requires --login."),
    )
    command.add_argument("--confirm-write", help="For writes, repeat this exact operation name.")
    command.add_argument("--output", help="Save JSON or download bytes to a new private file instead of stdout.")


def build_parser(operations, shell_available=False):
    """List the available commands without opening a browser or sending requests."""
    parser = argparse.ArgumentParser(description="Call generated endpoint methods. Help is local and sends no requests.")
    commands = parser.add_subparsers(dest="operation", required=True)
    if shell_available and "shell" not in operations:
        command = commands.add_parser("shell", help="Sign in once in Chrome, then run captured reads in this terminal.")
        command.set_defaults(interactive_shell=True)
    # Preserve an imported API endpoint that already owns the login command.
    if "login" not in operations and files(__package__).joinpath("_login.py").is_file():
        from ._login import add_login_arguments, run_login

        login_command = commands.add_parser("login", help="Sign in through a browser.")
        add_login_arguments(login_command)
        login_command.set_defaults(browser_login=run_login)

    functions = {}
    for name, operation in operations.items():
        function = load_operation_function(operation)
        functions[name] = function
        label = "WRITES remote data" if operation["write"] else "READS remote data"
        command = commands.add_parser(
            name,
            help=label,
            description=label + ". " + operation.get("description", ""),
            epilog=(
                "JSON input fields: " + describe_operation_inputs(operation, function) + ". Models use JSON objects; complex types may require "
                "the generated Python API."
            ),
        )
        add_operation_arguments(command, operation)
    return parser, functions


def validate_execution_options(options, operation):
    """Reject invalid inputs and unconfirmed writes before opening a browser."""
    if operation["write"] and options.confirm_write != options.operation:
        raise ValueError("This write requires --confirm-write " + options.operation)
    if options.browser_handoff:
        if (
            operation["kind"] != "graphql-operation"
            or operation["write"]
            or operation.get("httpMethod") != "POST"
            or operation.get("variables")
            or operation.get("download")
        ):
            raise ValueError("Browser handoff is read-only and requires a GraphQL POST query without variables or a download.")
        if not options.login_url or not options.profile:
            raise ValueError("Browser handoff requires --login-url and --profile.")
        if options.login or options.headers_stdin or options.browser or options.browser_path or options.session_header:
            raise ValueError("Browser handoff uses an existing Chrome session. Remove --login, --headers-stdin and temporary-browser options.")
    elif options.profile is not None:
        raise ValueError("Browser handoff requires --browser-handoff when supplying --profile.")
    if options.login and options.headers_stdin:
        raise ValueError("Browser login cannot be combined with --headers-stdin")
    has_browser_options = options.login_url or options.browser or options.browser_path or options.session_header
    if not (options.login or options.browser_handoff) and has_browser_options:
        raise ValueError("Browser options require --login")
    if options.login and not operation.get("browserReadPages") and not sys.stdin.isatty():
        raise ValueError("Browser login requires an interactive terminal")

    validate_service_url(options.url)
    if options.output and os.path.lexists(options.output):
        raise ValueError("Output already exists")


def validate_service_url(url):
    """Require HTTPS, except for loopback tests, and reject URL-embedded credentials."""
    parsed = urlsplit(url)
    local_http = parsed.scheme == "http" and parsed.hostname in {
        "localhost",
        "127.0.0.1",
        "::1",
    }
    if (parsed.scheme != "https" and not local_http) or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("Use HTTPS, or HTTP on a loopback address, without embedded credentials.")


def read_input_json(input_path):
    """Read one bounded JSON object for named endpoint arguments."""
    if not input_path:
        return {}
    source = Path(input_path)
    if source.stat().st_size > MAX_INPUT_JSON_BYTES:
        limit_mebibytes = MAX_INPUT_JSON_BYTES // BYTES_PER_MEBIBYTE
        raise ValueError(f"Input exceeds {limit_mebibytes} MiB")
    data = json.loads(source.read_text())
    if not isinstance(data, dict):
        raise ValueError("Input must be a JSON object")
    return data


def read_runtime_headers(enabled):
    """Read a bounded object without echoing its credential values."""
    if not enabled:
        return {}

    # Read bytes so the limit also holds for multi-byte UTF-8 credentials. One
    # extra byte detects overflow without consuming an unbounded input stream.
    raw_header_bytes = sys.stdin.buffer.read(MAX_RUNTIME_HEADERS_BYTES + 1)
    if len(raw_header_bytes) > MAX_RUNTIME_HEADERS_BYTES:
        limit_kibibytes = MAX_RUNTIME_HEADERS_BYTES // BYTES_PER_KIBIBYTE
        raise ValueError(f"Headers exceed {limit_kibibytes} KiB")
    headers = json.loads(raw_header_bytes.decode("utf-8"))
    if not isinstance(headers, dict):
        raise ValueError("Invalid runtime headers")
    for name, value in headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError("Invalid runtime headers")
        if "\n" in value or "\r" in value:
            raise ValueError("Invalid runtime headers")
    return headers


def bind_input_arguments(function, data):
    """Convert JSON into the upstream method's scalars, enums and typed models.

    The generated signatures define required fields. Their model adapters own
    nested validation, so the CLI does not implement a second API input schema.
    """
    parameters = input_parameters(function)
    if set(data) - parameters.keys():
        raise ValueError("Input has unknown fields; check operation help")

    hints = typing.get_type_hints(function)
    arguments = {name: convert(value, hints.get(name, typing.Any)) for name, value in data.items()}
    for name, parameter in parameters.items():
        if parameter.default is inspect.Parameter.empty and name not in arguments:
            raise ValueError("A required input is missing: " + name)
    return arguments


def enter_browser_transport(stack, options, operation, download_url):
    """Open a browser for the endpoint and, when present, its selected PDF."""
    if not options.login:
        return None
    pages = operation.get("browserReadPages")
    if pages:
        from .session_handoff import FreshBrowserReadTransport

        return stack.enter_context(FreshBrowserReadTransport(options.login_url or options.url, pages, options.browser or "chrome", options.browser_path))

    from .session_http import BrowserLoginTransport

    return stack.enter_context(
        BrowserLoginTransport(
            options.url,
            operation.get("httpMethod", "POST"),
            options.login_url,
            options.browser or "chrome",
            options.browser_path,
            options.session_header,
            download_url=download_url,
            operation_kind=browser_operation_kind(operation),
        )
    )


def browser_operation_kind(operation):
    """Prefer known SDK protocol and operation kind over request-body heuristics."""
    if operation["kind"] == "openapi":
        return "http"
    if operation["kind"] in {"graphql", "graphql-operation"}:
        return "mutation" if operation["write"] else "query"
    return None


def enter_generated_client(stack, options, operation, headers, transport):
    """Inject authentication transport while retaining the upstream client."""
    module = importlib.import_module(__package__ + ".client")
    if operation["kind"] == "openapi":
        client = module.Client(base_url=options.url, headers=headers, follow_redirects=False, allow_writes=operation["write"])
        if transport is not None:
            import httpx

            client.set_httpx_client(
                httpx.Client(
                    base_url=options.url,
                    transport=transport,
                    follow_redirects=False,
                )
            )
    else:
        client_options = {"url": options.url, "headers": headers}
        if transport is not None:
            import httpx

            client_options["http_client"] = stack.enter_context(httpx.Client(transport=transport, follow_redirects=False))
        if operation["kind"] == "graphql-operation":
            client_options["allow_writes"] = operation["write"]
        if options.browser_handoff:
            client_options.update(browser_handoff=True, login_url=options.login_url, profile_directory=options.profile)
        client = module.Client(**client_options)
    return stack.enter_context(client)


def execute_operation(options, operation, function, arguments, headers, state):
    """Call one generated method while its client and optional browser remain open.

    Set request uncertainty immediately before method invocation. ExitStack closes
    owned resources on success, cancellation and failure before result serialization."""
    with ExitStack() as stack:
        download_url = validate_graphql_inputs(options, operation, arguments)
        transport = enter_browser_transport(stack, options, operation, download_url)
        client = enter_generated_client(stack, options, operation, headers, transport)
        state.started = True
        if operation["kind"] == "openapi":
            file_type = importlib.import_module(__package__ + ".types").File
            response = function(client=client, **arguments)
            if int(response.status_code) >= FIRST_NON_SUCCESS_HTTP_STATUS:
                raise RuntimeError("Endpoint returned a non-success status")
            if response.parsed is None:
                return {"status": int(response.status_code)}
            if isinstance(response.parsed, file_type):
                return response.parsed.payload.read()
            return response.parsed

        method = getattr(client, operation["method"])
        return method(**arguments)


def validate_graphql_inputs(options, operation, arguments):
    """Validate captured GraphQL inputs and scope browser login to the selected file."""
    if operation["kind"] != "graphql-operation":
        return None

    from .operation_runtime import validate_arguments

    variables = validate_arguments(__package__, options.operation, arguments)
    if not operation.get("download"):
        return None
    if not options.output:
        raise ValueError("Downloads require --output with a new filename")
    if not options.login or operation["write"]:
        return None

    from .operation_runtime import DownloadContract

    return DownloadContract.from_dict(operation["download"]).expected_url(options.url, variables)


def write_result(result, output_path):
    """Serialize the result to stdout or an exclusively created private output file."""
    if isinstance(result, bytes):
        if not output_path:
            raise ValueError("Downloads require --output with a new filename")
        content = result
    else:
        text = json.dumps(serialize(result)) + "\n"
        if not output_path:
            print(text, end="")
            return
        content = text.encode()
    descriptor = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(content)


def show_failure(error, state):
    """Report bounded diagnostics without leaking inputs, credentials or server response bodies.

    Distinguish pre-call validation from potentially completed requests. A transport
    error after execution starts must never imply that retrying a write is safe."""
    if isinstance(error, ValueError) and not state.started:
        # Model errors may echo private inputs. Only our own validation messages
        # are eligible for display; all other diagnostics stay bounded.
        message = str(error)
        if not message.startswith(SAFE_INPUT_ERROR_PREFIXES):
            message = "Input validation failed. Check operation help."
        print(message, file=sys.stderr)
        return

    if type(error).__name__ == "OperationError" and type(getattr(error, "http_status", None)) is int:
        print(
            f"Endpoint returned HTTP {error.http_status}. " "No automatic retry occurred; check the service before retrying.",
            file=sys.stderr,
        )
        return

    if type(error).__name__ == "BrowserError":
        print(str(error), file=sys.stderr)
        return

    if not state.started:
        print(
            "Command setup failed before the endpoint method ran. " "Check the generated package and dependencies.",
            file=sys.stderr,
        )
        return

    print(
        "Endpoint call failed. A request may have succeeded; check the " "service before retrying. No automatic retry occurred.",
        file=sys.stderr,
    )


def main(args=None):
    """Run browser login, the captured read shell or a generated endpoint."""
    operations = json.loads(files(__package__).joinpath("_operations.json").read_text())
    shell = files(__package__).joinpath("_shell.json")
    parser, functions = build_parser(operations, shell_available=shell.is_file())
    options = parser.parse_args(args)
    if getattr(options, "interactive_shell", False):
        from ._shell import run_shell

        return run_shell(shell, operations)
    if hasattr(options, "browser_login"):
        return options.browser_login(options, parser)

    operation = operations[options.operation]
    function = functions[options.operation]
    state = RequestState()

    try:
        validate_execution_options(options, operation)
        data = read_input_json(options.input)
        headers = read_runtime_headers(options.headers_stdin)
        arguments = bind_input_arguments(function, data)
        result = execute_operation(options, operation, function, arguments, headers, state)
        write_result(result, options.output)
        return 0
    except KeyboardInterrupt:
        message = "Command cancelled. The temporary browser was closed." if options.login else "Command cancelled."
        print(message, file=sys.stderr)
        if state.started:
            print(
                "The request may have succeeded; check the service before retrying.",
                file=sys.stderr,
            )
        return CANCELLED_EXIT_CODE
    except Exception as error:
        show_failure(error, state)
        return 1


def entrypoint():
    """Exit the installed command with the status returned by main."""
    sys.exit(main())


if __name__ == "__main__":
    entrypoint()
