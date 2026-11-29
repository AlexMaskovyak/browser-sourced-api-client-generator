"""Preserve safe GraphQL source without exporting unrelated or private content."""

import json

import pytest
from graphql import parse

from website_client.discovery import operation
from website_client.operation_contracts import compile_operations

QUERY = "query  Find($id: ID) { result(id:$id) { id } }\n"


@pytest.mark.parametrize("fields", [("query",), ("variables", "query")])
def test_capture_keeps_standard_field_subset_and_excludes_private_values(fields):
    """Captured body order contains only standard names and removes private comments and values."""
    values = {"query": "# private@example.test\n" + QUERY, "variables": {"id": "private-record"}}
    payload = {field: values[field] for field in fields}
    payload["role"] = "private-role"

    captured = operation(payload)

    assert captured["postFields"] == list(fields)
    assert "private" not in json.dumps(captured)
    assert captured["document"] == "\n" + QUERY


def test_captured_literals_stay_unexported_with_source_preservation():
    """Keeping source whitespace does not expose captured scalar literals or defaults."""
    captured = operation({"query": 'query Find($id: ID = "private-record") { result(id:$id) { id } }'})

    assert captured["document"] is None
    assert "private-record" not in json.dumps(captured)


def test_compilation_keeps_source_order_and_excludes_unrelated_definitions():
    """A selected query retains reachable fragments in source order without unrelated operations or comments."""
    source = "fragment Z on Record { ...A }\nquery Find { result { ...Z } }\nfragment A on Record { id }\n"
    unrelated = "query Other { different }\nfragment Unused on Record { secret }\n# private@example.test\n"

    compiled = next(item for item in compile_operations((source + unrelated,)) if item.name == "Find")
    definitions = parse(compiled.document).definitions

    assert [part.name.value for part in definitions] == ["Z", "Find", "A"]
    assert "fragment Z on Record { ...A }" in compiled.document
    assert "private" not in compiled.document
    assert "Unused" not in compiled.document
    assert "Other" not in compiled.document


def test_equivalent_captures_keep_first_source_instead_of_conflicting():
    """Formatting-only differences deduplicate while the first captured document remains exact."""
    first = "query  Find { result { id } }\n"
    second = "query Find {\n result {id}\n}"

    compiled = compile_operations((first, second))

    assert len(compiled) == 1
    assert compiled[0].document == first


def test_filtered_documents_do_not_repeat_unrelated_whitespace():
    """Many short operations separated by large gaps produce bounded selected documents."""
    operation_count = 80
    gap = " " * 4000
    source = gap.join(f"query Read{index} {{ field{index} }}" for index in range(operation_count))

    compiled = compile_operations((source,))

    assert len(compiled) == operation_count
    assert all(len(item.document) < 100 for item in compiled)
    assert sum(len(item.document) for item in compiled) < len(source)
