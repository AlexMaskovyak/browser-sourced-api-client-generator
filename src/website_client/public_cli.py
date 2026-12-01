"""Expose the same public Python methods as deterministic CLI commands."""

import argparse
import importlib
import json
import sys
from importlib.resources import files

from ._cli import serialize


def boolean(value):
    """Accept explicit boolean values without leaking a parser traceback."""
    if value.lower() not in {"true", "false"}:
        raise argparse.ArgumentTypeError("Use true or false.")
    return value.lower() == "true"


QUERY_TYPES = {"string": str, "integer": int, "number": float, "boolean": boolean}


def add_query_argument(command, parameter):
    """Map one CLI flag to the generated method's keyword and omit it when unsupplied."""
    name = parameter["python"]
    command.add_argument(
        "--" + name.replace("_", "-"),
        dest=name,
        required=parameter["required"],
        type=QUERY_TYPES[parameter["type"]],
        default=argparse.SUPPRESS,
    )


def build_parser(operations, legacy):
    """Describe the available commands and parse only endpoint keywords into the namespace."""
    parser = argparse.ArgumentParser(description="Read the recorded website using your private login profile.")
    commands = parser.add_subparsers(required=True)
    for name, operation in operations.items():
        command = commands.add_parser(name.replace("_", "-"), help="Reads remote data.")
        for parameter in operation["parameters"]:
            add_query_argument(command, parameter)
    saved_commands = {name.replace("_", "-") for name in operations}
    for name in legacy:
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


def main(args=None):
    """Dispatch login, legacy or typed read commands and print JSON with an exit status."""
    arguments = list(sys.argv[1:] if args is None else args)
    if arguments and arguments[0] == "login":
        from ._login import main as login_main

        return login_main(arguments)
    legacy = json.loads(files(__package__).joinpath("_operations.json").read_text())
    metadata = json.loads(files(__package__).joinpath("_public.json").read_text())
    operations = metadata["operations"]
    if (
        arguments
        and arguments[0] in legacy
        and (arguments[0].replace("-", "_") not in operations or any(arg == "--url" or arg.startswith("--url=") for arg in arguments[1:]))
    ):
        from ._cli import main as legacy_main

        return legacy_main(arguments)
    parser = build_parser(operations, legacy)
    query_arguments = vars(parser.parse_args(arguments))
    # The first token is the validated command. Any keyword, including operation,
    # can therefore be used as an endpoint argument without affecting dispatch.
    name = arguments[0].replace("-", "_")
    try:
        client = importlib.import_module(__package__).Client()
        result = getattr(client, name)(**query_arguments)
        print(json.dumps(serialize(result)))
        return 0
    except Exception as error:
        from .runtime_profile import AUTHENTICATION_REQUIRED, ProfileError

        details = {"error": "request_failed"}
        if isinstance(error, ProfileError) or type(error).__name__ == "OperationError":
            details["error"] = str(error)
            if getattr(error, "code", None) == AUTHENTICATION_REQUIRED:
                details["error"] = error.diagnostic
                details["next_step"] = f"Run {parser.prog} login."
        print(json.dumps(details), file=sys.stderr)
        return 1


def entrypoint():
    """Exit the installed command with the status returned by the CLI dispatcher."""
    raise SystemExit(main())
