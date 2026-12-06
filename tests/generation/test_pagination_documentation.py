"""Pagination instructions require unambiguous query and response schema evidence."""

from types import SimpleNamespace
from typing import Any

import pytest

from website_client.public_generation import Parameter, pagination_fields


@pytest.mark.parametrize(
    ("parameters", "properties", "expected"),
    [
        (
            (Parameter("page-token", "page_token", "string", False),),
            {"rows": {"type": "array"}, "continuationToken": {"type": ["string", "null"]}},
            "continuationToken",
        ),
        ((Parameter("cursor", "cursor", "string", True),), {"rows": {"type": "array"}, "next_cursor": {"type": "string"}}, None),
        ((Parameter("filter", "filter_", "string", False),), {"rows": {"type": "array"}, "next_cursor": {"type": "string"}}, None),
        ((Parameter("cursor", "cursor", "string", False),), {"rows": {"type": "array"}}, None),
        (
            (Parameter("cursor", "cursor", "string", False),),
            {"rows": {"type": "array"}, "next_cursor": {"type": "string"}, "next_token": {"type": "string"}},
            None,
        ),
    ],
)
def test_pagination_examples_require_one_optional_cursor_and_one_continuation(
    parameters: tuple[Parameter, ...], properties: dict[str, dict[str, Any]], expected: str | None
) -> None:
    """Two-page instructions require one optional cursor and one unambiguous continuation field.

    Args:
        parameters: Public query arguments to render.
        properties: OpenAPI response properties, including list or cursor fields.
        expected: Continuation property name, or None when pagination is ambiguous.
    """
    operation = SimpleNamespace(parameters=parameters)
    spec = {"components": {"schemas": {"Collection": {"type": "object", "properties": properties}}}}

    expected_pair = (parameters[0], expected) if expected else None

    actual = pagination_fields(operation, spec, {"$ref": "#/components/schemas/Collection"})

    assert actual == expected_pair


@pytest.mark.parametrize(
    "schema",
    [
        True,
        {"properties": {"rows": {"type": "array"}, "next_cursor": True}},
        {"properties": {"rows": {"type": "array"}, "next_cursor": {"anyOf": [True, {"type": "string"}]}}},
        {"$ref": "#/components/schemas/BooleanSchema/properties"},
    ],
)
def test_unsupported_schema_evidence_falls_back_to_ordinary_examples(schema: bool | dict[str, Any]) -> None:
    """Boolean schemas and references through nonobjects leave the ordinary read examples in place.

    Args:
        schema: Response schema whose shape cannot establish pagination.
    """
    operation = SimpleNamespace(parameters=(Parameter("cursor", "cursor", "string", False),))
    spec = {"components": {"schemas": {"BooleanSchema": True}}}

    actual = pagination_fields(operation, spec, schema)

    assert actual is None
