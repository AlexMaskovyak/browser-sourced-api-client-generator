"""Keep captured standard GraphQL body fields without retaining captured values."""

import json

import httpx
import pytest

from website_client.operation_contracts import compile_operations
from website_client.operation_runtime import BoundOperation, OperationClient

QUERY = "query  Find($id: ID) { result(id:$id) { id } }\n"


@pytest.mark.parametrize("fields", [("query",), ("query", "variables"), ("variables", "query"), ("query", "operationName")])
@pytest.mark.parametrize("arguments", [{}, {"id": "fresh"}])
def test_runtime_preserves_observed_subsets_and_adds_caller_variables(monkeypatch, fields, arguments):
    """A call keeps omitted standard fields and adds variables only when the caller supplies values."""
    compiled = compile_operations((QUERY,))[0]
    bound = BoundOperation(compiled, "POST", False, post_fields=fields)
    monkeypatch.setattr("website_client.operation_runtime.contracts", lambda _package: {"Find": bound})
    requests = []

    def respond(request):
        """Save the one outgoing body and return an ordinary successful read."""
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"result": {"id": "fresh"}}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        with OperationClient("https://example.test/graphql", http_client=transport) as client:
            result = client._execute("Find", arguments)

    expected_fields = list(fields)
    if arguments and "variables" not in fields:
        expected_fields.append("variables")
    assert result == {"result": {"id": "fresh"}}
    assert len(requests) == 1
    assert list(requests[0]) == expected_fields
    assert requests[0]["query"] == QUERY
    if "variables" in expected_fields:
        assert requests[0]["variables"] == arguments
