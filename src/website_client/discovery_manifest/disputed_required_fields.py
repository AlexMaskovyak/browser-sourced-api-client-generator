"""Compare explicit field requirements at matching OpenAPI schema locations."""

import re
from collections.abc import Iterator

from ..browser import BrowserError
from ..definitions import openapi_document
from .records import Artifact, Kind

# Keys in these maps are chosen by the author, even when they resemble schema keywords.
NAMED_MAPS = {"properties", "patternProperties", "schemas", "$defs", "definitions", "responses", "content", "headers", "dependentSchemas"}
SAMPLE_KEYS = {"example", "examples", "default", "enum", "const"}
FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}")


def disputed_fields(existing: Artifact, candidate: Artifact) -> tuple[str, ...]:
    """Return sorted names of properties required by only one definition.

    Identical, invalid or incomparable documents yield no names. The caller
    still rejects the conflict if neither definition takes precedence.

    Args:
        existing: Definition initially selected for a service.
        candidate: Competing definition for the same service.
    """
    # Only competing OpenAPI definitions can explain a field disagreement.
    both_openapi = existing.kind is Kind.OPENAPI and candidate.kind is Kind.OPENAPI
    if not both_openapi:
        return ()
    if existing.sha256 == candidate.sha256:
        return ()

    # A diagnostic failure must never change the schema selection decision.
    try:
        existing_document = openapi_document(existing.content)
        candidate_document = openapi_document(candidate.content)
        disagreements = _differences(existing_document, candidate_document)
        distinct_fields = set(disagreements)
    except (BrowserError, RecursionError):
        return ()

    return tuple(sorted(distinct_fields))


def _differences(existing: object, candidate: object, *, named_map: bool = False) -> Iterator[str]:
    """Yield disputed field names at matching locations, skipping sample data.

    Args:
        existing: Node in the selected OpenAPI definition.
        candidate: Node at the same location in the competing definition.
        named_map: Treat keys as user-defined names instead of keywords, default false.
    """
    # Only matching locations can establish a disagreement.
    paired_lists = isinstance(existing, list) and isinstance(candidate, list)
    if paired_lists:
        for existing_item, candidate_item in zip(existing, candidate):
            yield from _differences(existing_item, candidate_item)
        return
    paired_mappings = isinstance(existing, dict) and isinstance(candidate, dict)
    if not paired_mappings:
        return

    # A property called default or example is a schema, unlike the corresponding keyword.
    if not named_map:
        yield from _disputed_properties(existing, candidate)
    shared_keys = existing.keys() & candidate.keys()
    comparable_keys = (key for key in shared_keys if named_map or _is_schema_key(key))
    for key in comparable_keys:
        child_is_map = not named_map and key in NAMED_MAPS
        yield from _differences(existing[key], candidate[key], named_map=child_is_map)


def _disputed_properties(existing: dict[str, object], candidate: dict[str, object]) -> Iterator[str]:
    """Yield safe field names required by exactly one of two object schemas.

    Args:
        existing: Original schema, possibly without declared properties.
        candidate: Competing schema at the same location.
    """
    # Explicit object schemas can require fields without defining their types.
    both_objects = _is_object_schema(existing) and _is_object_schema(candidate)
    if not both_objects:
        return

    # Restrict diagnostics to field names, never sample values.
    existing_required = _required_names(existing)
    candidate_required = _required_names(candidate)
    disputed = existing_required ^ candidate_required
    yield from (name for name in disputed if FIELD_NAME.fullmatch(name))


def _is_object_schema(node: dict[str, object]) -> bool:
    """Return whether a definition node describes an object with or without property declarations.

    Args:
        node: OpenAPI mapping outside examples and user-defined name maps.
    """
    return node.get("type") == "object" or isinstance(node.get("properties"), dict)


def _required_names(schema: dict[str, object]) -> set[str]:
    """Return required property names or an empty set for absent or boolean requirements.

    Args:
        schema: OpenAPI node whose required array describes object properties.
    """
    # OpenAPI parameters also have a boolean required keyword.
    names = schema.get("required")
    if not isinstance(names, list):
        return set()
    return {name for name in names if isinstance(name, str)}


def _is_schema_key(key: object) -> bool:
    """Return whether to compare the child instead of treating it as data or an extension.

    Args:
        key: Shared mapping key from a JSON or YAML definition.
    """
    # Vendor extensions can carry arbitrary example data.
    standard_key = isinstance(key, str) and not key.startswith("x-")
    return standard_key and key not in SAMPLE_KEYS
