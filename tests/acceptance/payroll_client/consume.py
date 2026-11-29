"""Invoke installed generated SDK methods without the generator checkout or a custom HTTP request."""

import importlib
import inspect
import json
import sys
import typing
from pathlib import Path


def serialize(value):
    """Convert upstream response models to JSON without changing their fields."""
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, list):
        return [serialize(item) for item in value]
    if isinstance(value, dict):
        return {key: serialize(item) for key, item in value.items()}
    return value


def invoke(operation, arguments, url, headers, confirmed, output):
    """Call the actual generated operation and preserve raw download bytes when requested."""
    package = importlib.import_module(operation["package"])
    assert not Path(package.__file__).is_relative_to("/work"), "Consumer imported source rather than its installed wheel"
    client_class = importlib.import_module(operation["package"] + ".client").Client
    if operation["kind"] == "graphql-operation":
        with client_class(url, headers=headers, allow_writes=confirmed) as client:
            result = getattr(client, operation["method"])(**arguments)
        if output and isinstance(result, bytes):
            Path(output).write_bytes(result)
            return {"downloaded": True}
        if output and isinstance(result, Path):
            Path(output).write_bytes(result.read_bytes())
            return {"downloaded": True}
        return result

    endpoint = importlib.import_module(operation["module"]).sync_detailed
    hints = typing.get_type_hints(endpoint)
    converted = {}
    for name, value in arguments.items():
        annotation = hints.get(name, inspect.Parameter.empty)
        converted[name] = annotation.from_dict(value) if isinstance(value, dict) and hasattr(annotation, "from_dict") else value
    client_options = {"base_url": url, "headers": headers, "follow_redirects": False}
    if operation["write"]:
        supports_confirmation = "allow_writes" in inspect.signature(client_class).parameters
        assert not confirmed or supports_confirmation, "Installed Python REST client lacks the allow_writes confirmation capability"
        if supports_confirmation:
            client_options["allow_writes"] = confirmed
    with client_class(**client_options) as client:
        response = endpoint(client=client, **converted)
    assert 200 <= int(response.status_code) < 300, f"Generated operation returned HTTP {response.status_code}"
    if output:
        Path(output).write_bytes(response.content)
        return {"downloaded": True}
    return serialize(response.parsed)


def main():
    """Read only caller inputs and temporary signed-in headers, then print the generated result."""
    inputs = json.loads(Path(sys.argv[1]).read_text())
    result = invoke(**inputs, headers=json.load(sys.stdin))
    print(json.dumps(serialize(result)))


if __name__ == "__main__":
    main()
