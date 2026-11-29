"""Pagination instructions require unambiguous query and response schema evidence."""

from types import SimpleNamespace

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
def test_pagination_examples_require_one_optional_cursor_and_one_continuation(parameters, properties, expected):
    """Only an unambiguous collection with an optional cursor receives two-page instructions."""
    operation = SimpleNamespace(parameters=parameters)
    spec = {"components": {"schemas": {"Collection": {"type": "object", "properties": properties}}}}

    actual = pagination_fields(operation, spec, {"$ref": "#/components/schemas/Collection"})

    assert actual == ((parameters[0], expected) if expected else None)


@pytest.mark.parametrize(
    "schema",
    [
        True,
        {"properties": {"rows": {"type": "array"}, "next_cursor": True}},
        {"properties": {"rows": {"type": "array"}, "next_cursor": {"anyOf": [True, {"type": "string"}]}}},
        {"$ref": "#/components/schemas/BooleanSchema/properties"},
    ],
)
def test_unsupported_schema_evidence_falls_back_to_ordinary_examples(schema):
    """Boolean schemas and references through nonobjects cannot break optional documentation generation."""
    operation = SimpleNamespace(parameters=(Parameter("cursor", "cursor", "string", False),))
    spec = {"components": {"schemas": {"BooleanSchema": True}}}

    assert pagination_fields(operation, spec, schema) is None
