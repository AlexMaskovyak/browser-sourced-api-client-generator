"""Compare explicit field requirements at matching OpenAPI schema locations."""

import re
from collections.abc import Iterator

from ..browser import BrowserError
from ..definitions import openapi_document
from .records import Artifact, Kind


def disputed_fields(existing: Artifact, candidate: Artifact) -> tuple[str, ...]:
    """Return sorted names of properties required by only one definition.

    Identical, invalid or incomparable documents yield no names. The caller
    still rejects the conflict if neither definition takes precedence.

    Args:
        existing: Definition initially selected for a service.
        candidate: Competing definition for the same service.
    """
    if existing.kind is not Kind.OPENAPI or candidate.kind is not Kind.OPENAPI:
        return ()
    if existing.sha256 == candidate.sha256:
        return ()

    try:
        existing_document = openapi_document(existing.content)
        candidate_document = openapi_document(candidate.content)
        disagreements = _differences(existing_document, candidate_document)
        distinct_fields = set(disagreements)
    except (BrowserError, RecursionError):
        return ()

    return tuple(sorted(distinct_fields))


def _differences(existing: object, candidate: object) -> Iterator[str]:
    """Yield disputed field names at matching locations, skipping sample data.

    Args:
        existing: Node in the selected OpenAPI definition.
        candidate: Node at the same location in the competing definition.
    """
    if isinstance(existing, list) and isinstance(candidate, list):
        for existing_item, candidate_item in zip(existing, candidate):
            yield from _differences(existing_item, candidate_item)
        return
    if not isinstance(existing, dict) or not isinstance(candidate, dict):
        return

    yield from _disputed_properties(existing, candidate)
    shared_keys = existing.keys() & candidate.keys()
    schema_keys = (key for key in shared_keys if _is_schema_key(key))
    for key in schema_keys:
        yield from _differences(existing[key], candidate[key])


def _disputed_properties(existing: dict[str, object], candidate: dict[str, object]) -> Iterator[str]:
    """Yield safe property names whose required status differs between two object schemas.

    Args:
        existing: Original schema, possibly without declared properties.
        candidate: Competing schema at the same location.
    """
    existing_properties = existing.get("properties")
    candidate_properties = candidate.get("properties")
    if not isinstance(existing_properties, dict) or not isinstance(candidate_properties, dict):
        return

    existing_required = _required_names(existing)
    candidate_required = _required_names(candidate)
    disputed = existing_required ^ candidate_required
    declared = existing_properties.keys() | candidate_properties.keys()
    for name in disputed & declared:
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}", name):
            yield name


def _required_names(schema: dict[str, object]) -> set[str]:
    """Return required property names or an empty set for absent or boolean requirements.

    Args:
        schema: OpenAPI node whose required array describes object properties.
    """
    names = schema.get("required")
    if not isinstance(names, list):
        return set()
    return {name for name in names if isinstance(name, str)}


def _is_schema_key(key: object) -> bool:
    """Return whether to compare the child instead of treating it as data or an extension.

    Args:
        key: Shared mapping key from a JSON or YAML definition.
    """
    if not isinstance(key, str) or key.startswith("x-"):
        return False
    return key not in {"example", "examples", "default", "enum", "const"}
