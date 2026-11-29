"""Run captured read operations after one sign-in in owned Chrome."""

import json
import sys
from contextlib import ExitStack

import httpx

from .browser import MISSING_BROWSER_MESSAGE, BrowserError


def run_shell(configuration, operations):
    """Collect an in-memory session, close Chrome, and run the terminal session."""
    from .client import Client
    from .session_handoff import FreshReadSignIn, SignedInReads

    try:
        settings = json.loads(configuration.read_text())
        selected = {name: operations[name] for name in settings["operations"]}
        endpoint = settings["endpoint"]
        operation_pages = [(name, operation["browserReadPages"]) for name, operation in selected.items()]
        sign_in = FreshReadSignIn(settings["loginStart"], operation_pages)
        with ExitStack() as stack:
            transport = SignedInReads({})
            http_client = stack.enter_context(httpx.Client(transport=transport, follow_redirects=False))
            client = stack.enter_context(Client(url=endpoint, http_client=http_client))
            requests = _prepare_reads(client, selected)
            prompt = "Sign in and complete verification in Chrome. The client prompt opens after Chrome closes."
            transport.set_captured_headers(sign_in.capture(requests, prompt=prompt))
            return _commands(client, selected)
    except KeyboardInterrupt:
        print("Shell cancelled.", file=sys.stderr)
        return 130
    except BrowserError as error:
        message = str(error)
        if message == MISSING_BROWSER_MESSAGE:
            message = "Chrome was not found. Install Chrome and run the shell again."
        print(message, file=sys.stderr)
    except Exception:
        print("Could not start the shell. Check the generated package and dependencies.", file=sys.stderr)
    return 1


def _prepare_reads(client, operations):
    """Validate the generated contracts and build the requests without sending them."""
    requests = {}
    for name in operations:
        request, bound, _ = client._prepare_request(name, {})
        if bound.operation.kind != "query" or bound.operation.variables or bound.method != "POST" or bound.download is not None:
            raise BrowserError("The shell requires captured GraphQL POST queries without inputs or downloads.")
        requests[name] = request
    return requests


def _commands(client, operations):
    """Read shell commands until the caller leaves or the session expires."""
    from .operation_runtime import OperationError

    print("Type list, describe NAME, run NAME, or exit.")
    while True:
        print("client> ", end="", flush=True)
        line = sys.stdin.readline()
        words = line.split()
        if not line or words == ["exit"]:
            return 0
        if not words:
            continue
        if words == ["list"]:
            print("\n".join(operations))
            continue
        if len(words) != 2 or words[0] not in {"describe", "run"}:
            print("Enter list, describe NAME, run NAME, or exit.", file=sys.stderr)
            continue
        command, name = words
        operation = operations.get(name)
        if operation is None:
            print("Unknown read. Enter list to see the available names.", file=sys.stderr)
            continue
        if command == "describe":
            print(f"{name} reads data with a GraphQL POST and takes no inputs.\n{operation['document']}")
            continue
        try:
            method = getattr(client, operation["method"])
            print(json.dumps(method()))
        except OperationError as error:
            if error.http_status in {401, 403}:
                print(f"Session expired (HTTP {error.http_status}). Start a new shell to sign in again.", file=sys.stderr)
                return 1
            if type(error.http_status) is int:
                print(f"Read failed with HTTP {error.http_status}. No automatic retry occurred.", file=sys.stderr)
            else:
                print("Read failed. No automatic retry occurred.", file=sys.stderr)
        except Exception:
            print("Read failed. No automatic retry occurred.", file=sys.stderr)
