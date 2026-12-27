"""Compare explicit field requirements at matching OpenAPI schema locations."""

import re
from collections.abc import Iterator

from ..browser import BrowserError
from ..definitions import openapi_document
from .records import Artifact, Kind

# A schema map contains user-defined names. A schema keyword contains schemas directly.
SCHEMA_MAPS = frozenset({"properties", "patternProperties", "schemas", "$defs", "definitions", "dependentSchemas"})
SCHEMA_KEYWORDS = frozenset(
    {
        "schema",
        "items",
        "prefixItems",
        "allOf",
        "anyOf",
        "oneOf",
        "not",
        "if",
        "then",
        "else",
        "additionalProperties",
        "contains",
        "propertyNames",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)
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


def _differences(existing: object, candidate: object, *, context: str = "document") -> Iterator[str]:
    """Yield disputed field names at matching locations, skipping sample data.

    Args:
        existing: Node in the selected OpenAPI definition.
        candidate: Node at the same location in the competing definition.
        context: OpenAPI container or schema location, starting at the document root by default.
    """
    # Only matching locations can establish a disagreement.
    paired_lists = isinstance(existing, list) and isinstance(candidate, list)
    if paired_lists:
        for existing_item, candidate_item in zip(existing, candidate):
            yield from _differences(existing_item, candidate_item, context=context)
        return
    paired_mappings = isinstance(existing, dict) and isinstance(candidate, dict)
    if not paired_mappings:
        return

    # Compare requirements only inside actual schema locations, never in example data.
    if context == "schema":
        yield from _disputed_properties(existing, candidate)
    shared_keys = existing.keys() & candidate.keys()
    for key in shared_keys:
        child_context = _child_context(context, key)
        if child_context is not None:
            yield from _differences(existing[key], candidate[key], context=child_context)


def _child_context(
    context: str,
    key: object,
    *,
    schema_maps: frozenset[str] = SCHEMA_MAPS,
    schema_keywords: frozenset[str] = SCHEMA_KEYWORDS,
) -> str | None:
    """Return the next comparison context or None for sample data, extensions and unrelated keywords.

    Args:
        context: Parent OpenAPI container, schema or map of named schemas.
        key: Child key from either JSON or YAML.
        schema_maps: Keywords introducing named schemas, default SCHEMA_MAPS.
        schema_keywords: Keywords containing schemas or schema arrays, default SCHEMA_KEYWORDS.
    """
    # Property names are data model identifiers even when they resemble reserved keywords.
    if context == "schema_map":
        return "schema"
    if not isinstance(key, str):
        return None
    if key.startswith("x-"):
        return None

    # A default response contains a response definition. A schema default contains a sample.
    if key == "default":
        return "response" if context == "responses" else None
    if key in {"example", "examples", "enum", "const"}:
        return None
    if key in schema_maps:
        return "schema_map"
    if key in schema_keywords:
        return "schema"
    if context == "schema":
        return None
    return key


def _disputed_properties(existing: dict[str, object], candidate: dict[str, object], *, field_name: re.Pattern[str] = FIELD_NAME) -> Iterator[str]:
    """Yield safe field names required by exactly one of two schemas, even without properties.

    Args:
        existing: Original schema at a known schema location.
        candidate: Competing schema at the same location.
        field_name: Allowed diagnostic name pattern, default FIELD_NAME.
    """
    # JSON Schema permits a required list without type or property declarations.
    existing_required = _required_names(existing)
    candidate_required = _required_names(candidate)
    disputed = existing_required ^ candidate_required
    safe_names = (name for name in disputed if field_name.fullmatch(name))
    yield from safe_names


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
