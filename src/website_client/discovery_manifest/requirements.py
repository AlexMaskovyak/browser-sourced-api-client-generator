"""Compare explicit field requirements at matching OpenAPI schema locations."""

import re

from ..browser import BrowserError
from ..definitions import openapi_document
from .records import Artifact, Kind


def disputed_fields(first: Artifact, second: Artifact) -> tuple[str, ...]:
    """Return sorted disputed property names, or an empty tuple for incomparable documents.

    Args:
        first: Earlier OpenAPI document for the same service.
        second: Other definition competing for that service.
    """
    if first.kind is not Kind.OPENAPI or second.kind is not Kind.OPENAPI or first.sha256 == second.sha256:
        return ()
    try:
        left = openapi_document(first.content)
        right = openapi_document(second.content)
        return tuple(sorted(_differences(left, right)))
    except (BrowserError, RecursionError):
        return ()


def _differences(left: object, right: object) -> set[str]:
    """Find disagreements in matching schema nodes without inspecting sample data.

    Args:
        left: First decoded document subtree.
        right: Second subtree at the same structural location.
    """
    if isinstance(left, list) and isinstance(right, list):
        return set().union(*(_differences(a, b) for a, b in zip(left, right)))
    if not isinstance(left, dict) or not isinstance(right, dict):
        return set()
    differences = set()
    first, second = left.get("properties"), right.get("properties")
    if isinstance(first, dict) and isinstance(second, dict):
        required = _required(left) ^ _required(right)
        differences.update(name for name in required if (name in first or name in second) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}", name))
    for key in left.keys() & right.keys():
        if isinstance(key, str) and key not in {"example", "examples", "default", "enum", "const"} and not key.startswith("x-"):
            differences.update(_differences(left[key], right[key]))
    return differences


def _required(schema: dict[str, object]) -> set[str]:
    """Return declared property names, ignoring boolean requirements on parameters.

    Args:
        schema: Decoded schema node with an optional required array.
    """
    names = schema.get("required")
    return {name for name in names if isinstance(name, str)} if isinstance(names, list) else set()
