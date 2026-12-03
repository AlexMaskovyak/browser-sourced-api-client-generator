"""Keep captured standard GraphQL body fields without retaining captured values."""

import json

import httpx
import pytest

from website_client.operation_contracts import compile_operations
from website_client.operation_runtime import BoundOperation, OperationClient

QUERY = "query  Find($id: ID) { result(id:$id) { id } }\n"


@pytest.mark.parametrize("fields", [("query",), ("query", "variables"), ("variables", "query"), ("query", "operationName")])
@pytest.mark.parametrize("arguments", [{}, {"id": "fresh"}])
def test_runtime_preserves_observed_subsets_and_adds_caller_variables(
    monkeypatch: pytest.MonkeyPatch, fields: tuple[str, ...], arguments: dict[str, str], *, recorded_query: str = QUERY
) -> None:
    """A call keeps omitted standard fields and adds variables only when the caller supplies values.

    Args:
        monkeypatch: Substitutes operation metadata without creating a generated package.
        fields: Observed order and presence of standard POST fields.
        arguments: Fresh GraphQL variable values supplied by the caller.
        recorded_query: Original query text expected on the wire.
    """
    compiled = compile_operations((recorded_query,))[0]
    bound = BoundOperation(compiled, "POST", False, post_fields=fields)
    monkeypatch.setattr("website_client.operation_runtime.contracts", lambda _package: {"Find": bound})
    requests: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Save the one outgoing body and return an ordinary successful read.

        Args:
            request: HTTP request sent by the generated operation.
        """
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"result": {"id": "fresh"}}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        with OperationClient("https://example.test/graphql", http_client=transport) as client:
            result = client._execute("Find", arguments)

    expected_fields = list(fields)
    if arguments and "variables" not in fields:
        expected_fields.append("variables")
    assert result == {"result": {"id": "fresh"}}, "The runtime must return the decoded GraphQL data."
    assert len(requests) == 1, "The operation must send exactly one HTTP request."

    sent_body = requests[0]
    assert list(sent_body) == expected_fields, "The request must retain the captured field order and omit unneeded fields."
    assert sent_body["query"] == recorded_query, "The request must keep the captured query document."
    if "variables" in expected_fields:
        assert sent_body["variables"] == arguments, "The request must use the caller's fresh variable values."
