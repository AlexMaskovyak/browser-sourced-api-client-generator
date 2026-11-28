"""Validate captured operation contracts independently of a server schema."""

from pathlib import Path
import pytest
from website_client.operation_contracts import compile_operations, validate_variables

DOC = (
    Path(__file__).resolve().parents[1] / "fixtures/captured-operations.graphql"
).read_text()


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not graphql",
        "{ item { id } }",
        "subscription Events { event { id } }",
        "query Q { item(id: $unknown) { id } }",
        "query Q($id: ID!) { item { id } }",
        "query Q($id: ID!, $id: ID!) { item(id: $id) { id } }",
        "query Q { item { ...Absent } }",
        "query Q { item { ...A } } fragment A on Item { ...B } fragment B on Item { ...A }",
        "query Q { one } query Q { two }",
        "query One { one } query ONE { two }",
        "type Query { item: String }",
    ],
)
def test_invalid_or_ambiguous_operations_are_rejected(text):
    """Each invalid or ambiguous captured GraphQL document fails compilation."""
    with pytest.raises(ValueError):
        compile_operations((text,))


def test_defaults_nullability_scalars_and_fragments_without_a_schema():
    """Compiled operations validate scalar inputs and retain only their required fragments."""
    operation = next(item for item in compile_operations((DOC,)) if item.name == "Find")

    assert validate_variables(operation, {"id": "7"}) == {"id": "7"}
    assert validate_variables(operation, {"id": 7, "label": None}) == {
        "id": 7,
        "label": None,
    }

    assert "fragment Fields" in operation.document
    assert "mutation Create" not in operation.document
    for data in [
        {"id": None},
        {"id": True},
        {"id": "7", "limit": None},
        {"id": "7", "limit": 2**40},
        {"id": "7", "extra": 1},
    ]:
        with pytest.raises(ValueError):
            validate_variables(operation, data)


def test_fragment_names_are_scoped_to_each_captured_request():
    """Identically named fragments keep their own request-specific fields after compilation."""
    sources = (
        "query One { item { ...F } } fragment F on Item { id }",
        "query Two { item { ...F } } fragment F on Item { name }",
    )

    operations = compile_operations(sources)
    first_document = operations[0].document
    second_document = operations[1].document

    assert "id" in first_document
    assert "name" not in first_document
    assert "name" in second_document


def test_reserved_python_names_get_safe_parameters():
    """Reserved Python parameter names map back to their original GraphQL variable names."""
    operation = compile_operations(
        (
            "query Close($class: ID!, $self: ID!, $__private: ID!) { a(a:$class,b:$self,c:$__private) }",
        )
    )[0]

    assert operation.method == "operation_close"
    values = {item.parameter: "7" for item in operation.variables}

    assert validate_variables(operation, values) == {
        "class": "7",
        "self": "7",
        "__private": "7",
    }


def test_zero_input_operation_supports_absent_variable_definitions(monkeypatch):
    """An absent variable-definition list compiles to an operation accepting no inputs."""
    from graphql import parse
    import website_client.operation_contracts as contracts

    document = parse("query Ping { __typename }")
    # graphql-core 3.3 represents an absent variable list as None; 3.2 uses ().
    document.definitions[0].variable_definitions = None
    monkeypatch.setattr(contracts, "parse", lambda *_args, **_kwargs: document)

    operation = compile_operations(("query Ping { __typename }",))[0]

    assert operation.variables == ()
    assert validate_variables(operation, {}) == {}
