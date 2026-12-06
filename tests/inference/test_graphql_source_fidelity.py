"""Preserve safe GraphQL source without exporting unrelated or private content."""

import json

import pytest
from graphql import parse

from website_client.discovery import operation
from website_client.operation_contracts import compile_operations

QUERY = "query  Find($id: ID) { result(id:$id) { id } }\n"


@pytest.mark.parametrize("fields", [("query",), ("variables", "query")])
def test_capture_keeps_standard_field_subset_and_excludes_private_values(fields: tuple[str, ...], *, recorded_query: str = QUERY) -> None:
    """Captured body order contains only standard names and removes private comments and values.

    Args:
        fields: Standard field names, in the order observed in the request body.
        recorded_query: Safe GraphQL source that must survive redaction exactly.
    """
    values = {"query": "# private@example.test\n" + recorded_query, "variables": {"id": "private-record"}}
    payload = {field: values[field] for field in fields}
    payload["role"] = "private-role"

    captured = operation(payload)

    assert captured is not None, "Discovery must retain the safe named query."
    assert captured["postFields"] == list(fields), "The captured request must keep only the observed standard field names, in order."
    assert "private" not in json.dumps(captured), "Discovery must remove private comments, fields, and argument values."
    assert captured["document"] == "\n" + recorded_query, "Redaction must preserve the query spelling and whitespace."


def test_captured_literals_stay_unexported_with_source_preservation() -> None:
    """Keeping source whitespace does not expose captured scalar literals or defaults."""
    captured = operation({"query": 'query Find($id: ID = "private-record") { result(id:$id) { id } }'})

    assert captured is not None, "Discovery must keep the operation metadata even when its source is private."
    assert captured["document"] is None, "A document containing a scalar literal must be omitted from the capture."
    assert "private-record" not in json.dumps(captured), "The exported operation metadata must exclude the captured literal."


def test_compilation_keeps_source_order_and_excludes_unrelated_definitions() -> None:
    """A selected query retains reachable fragments in source order without unrelated operations or comments."""
    source = "fragment Z on Record { ...A }\nquery Find { result { ...Z } }\nfragment A on Record { id }\n"
    unrelated = "query Other { different }\nfragment Unused on Record { secret }\n# private@example.test\n"

    compiled_operations = compile_operations((source + unrelated,))
    matching_operations = (item for item in compiled_operations if item.name == "Find")
    compiled = next(matching_operations)
    definitions = parse(compiled.document).definitions

    assert [part.name.value for part in definitions] == ["Z", "Find", "A"], "The query and reachable fragments must keep their original source order."
    assert "fragment Z on Record { ...A }" in compiled.document, "Compiling must preserve the original fragment spelling."
    assert "private" not in compiled.document, "Comments must be absent from the compiled document."
    assert "Unused" not in compiled.document, "An unreferenced fragment must be omitted."
    assert "Other" not in compiled.document, "A separate operation must not be copied into the selected query."


def test_equivalent_captures_keep_first_source_instead_of_conflicting() -> None:
    """Formatting-only differences deduplicate while the first captured document remains exact."""
    first = "query  Find { result { id } }\n"
    second = "query Find {\n result {id}\n}"

    compiled = compile_operations((first, second))

    assert len(compiled) == 1, "Equivalent captures must compile to a single operation."
    assert compiled[0].document == first, "Deduplication must keep the first captured source text."


def test_filtered_documents_do_not_repeat_unrelated_whitespace() -> None:
    """Many short operations separated by large gaps produce bounded selected documents."""
    operation_count = 80
    gap = " " * 4000
    source = gap.join(f"query Read{index} {{ field{index} }}" for index in range(operation_count))

    compiled = compile_operations((source,))

    assert len(compiled) == operation_count, "Every named query must compile."
    operation_lengths = [len(item.document) for item in compiled]
    assert max(operation_lengths) < 100, "A compiled operation must exclude the whitespace around other queries."
    assert sum(operation_lengths) < len(source), "Combined output must stay smaller than the original padded document."
