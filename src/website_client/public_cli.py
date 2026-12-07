"""Expose the same public Python methods as deterministic CLI commands."""

import argparse
import importlib
import json
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from importlib.resources import files
from typing import Literal, NotRequired, TypedDict

from ._cli import serialize
from .http_response import AUTHENTICATION_REQUIRED


def boolean(value: str) -> bool:
    """Convert explicitly supplied CLI text to a boolean operation argument.

    Args:
        value: Text passed with a generated boolean flag.

    Returns:
        True for `true` or `t`, and False for `false` or `f`. Letter case is ignored.

    Raises:
        argparse.ArgumentTypeError: Any other text makes argparse reject the flag value.
    """
    match value.lower():
        case "true" | "t":
            return True
        case "false" | "f":
            return False
        case _:
            raise argparse.ArgumentTypeError("Use true, false, t, or f.")


SCALAR_TYPES = {"string": str, "integer": int, "number": float, "boolean": boolean}


class _Argument(TypedDict):
    """Fields the CLI uses to expose a generated operation argument."""

    python: str
    required: bool
    type: Literal["string", "integer", "number", "boolean"]
    wire: str
    location: NotRequired[Literal["path", "query"]]
    description: NotRequired[str]


class _PublicOperation(TypedDict):
    """Fields the CLI uses to expose a generated read."""

    parameters: list[_Argument]


def add_operation_argument(
    command: argparse.ArgumentParser, parameter: _Argument, *, scalar_types: Mapping[str, Callable[[str], object]] = SCALAR_TYPES
) -> None:
    """Map a CLI flag to its Python keyword and omit it when unsupplied.

    Args:
        command: Parser for the saved-session read.
        parameter: Recorded keyword, scalar type and requiredness.
        scalar_types: CLI value converters keyed by OpenAPI scalar type.
    """
    name = parameter["python"]
    location = parameter.get("location")
    help_text = parameter.get("description") or None
    if help_text is None and location is not None:
        help_text = f"Value for the {parameter['wire']} {location} parameter."
    command.add_argument(
        "--" + name.replace("_", "-"),
        dest=name,
        required=parameter["required"],
        type=scalar_types[parameter["type"]],
        default=argparse.SUPPRESS,
        metavar="{true,false,t,f}" if parameter["type"] == "boolean" else None,
        help=help_text.replace("%", "%%") if help_text else None,
    )


def build_parser(operations: Mapping[str, _PublicOperation], explicit_address_commands: Iterable[str]) -> argparse.ArgumentParser:
    """Describe the available commands and parse only endpoint keywords into the namespace.

    Args:
        operations: Recorded public reads and their CLI arguments, keyed by Python method name.
        explicit_address_commands: Commands for callers supplying their own API address.
    """
    parser = argparse.ArgumentParser(description="Read the recorded website using your private login profile.")
    commands = parser.add_subparsers(required=True)
    for name, operation in operations.items():
        command = commands.add_parser(name.replace("_", "-"), help="Reads remote data.")
        for parameter in operation["parameters"]:
            add_operation_argument(command, parameter)
    saved_commands = {name.replace("_", "-") for name in operations}
    for name in explicit_address_commands:
        if name == "login" or name in saved_commands:
            continue
        commands.add_parser(
            name,
            add_help=False,
            help="Call an explicitly supplied API address. Requires --url.",
        )
    commands.add_parser(
        "login",
        add_help=False,
        help="Explicitly sign in and renew the private profile.",
    )
    return parser


def main(args: Sequence[str] | None = None, *, authentication_required_code: str = AUTHENTICATION_REQUIRED) -> int:
    """Dispatch login, explicit-address commands or saved-session reads and print JSON with an exit status.

    Args:
        args: Command arguments without the program name. Omit to read the process arguments.
        authentication_required_code: Diagnostic code for a missing or expired private session.

    Returns:
        Zero after a successful command or one when a saved-session read fails.
        Login and explicit-address operations return their own command's status.

    Raises:
        SystemExit: Argparse exits with status zero for help or two for invalid arguments.
    """
    arguments = list(sys.argv[1:] if args is None else args)
    command_name = arguments[0] if arguments else ""
    if command_name == "login":
        from ._login import main as login_main

        return login_main(arguments)
    explicit_address_commands = json.loads(files(__package__).joinpath("_operations.json").read_text())
    metadata = json.loads(files(__package__).joinpath("_public.json").read_text())
    operations = metadata["operations"]
    method_name = command_name.replace("-", "_")
    supports_saved_session = method_name in operations
    url_options = (argument for argument in arguments[1:] if argument == "--url" or argument.startswith("--url="))
    caller_supplied_url = any(url_options)

    # A command can support both entry points. An explicit URL selects the
    # caller-configured connection instead of the saved profile.
    use_explicit_address = command_name in explicit_address_commands and (caller_supplied_url or not supports_saved_session)
    if use_explicit_address:
        from ._cli import main as explicit_address_main

        return explicit_address_main(arguments)
    parser = build_parser(operations, explicit_address_commands)
    operation_arguments = vars(parser.parse_args(arguments))
    # The first token is the validated command. Any keyword, including operation,
    # can therefore be used as an endpoint argument without affecting dispatch.
    try:
        client = importlib.import_module(__package__).Client()
        result = getattr(client, method_name)(**operation_arguments)
        print(json.dumps(serialize(result)))
        return 0
    except Exception as error:
        from .runtime_profile import ProfileError

        details = {"error": "request_failed"}
        if isinstance(error, ProfileError) or type(error).__name__ == "OperationError":
            details["error"] = str(error)
            if getattr(error, "code", None) == authentication_required_code:
                details["error"] = error.diagnostic
                details["next_step"] = f"Run {parser.prog} login."
        print(json.dumps(details), file=sys.stderr)
        return 1


def entrypoint() -> None:
    """Exit the installed command with the status returned by the CLI dispatcher."""
    raise SystemExit(main())
