"""Save sanitized GraphQL POSTs with standard compact browser JSON encoding."""

import json

import pytest

from website_client.discovery import Discovery
from website_client.graphql_approvals import ApprovalCapture, PendingGrant, Transfer

QUERY = "query  ReadStatus { status { ready } }\n"


@pytest.mark.parametrize("fields", [("query",), ("variables", "query"), ("operationName", "variables", "query")])
def test_saved_graphql_body_is_compact_and_keeps_standard_fields(fields: tuple[str, ...], *, recorded_query: str = QUERY) -> None:
    """A saved safe GraphQL body keeps standard field order and removes observed variable values.

    Args:
        fields: Observed standard POST fields in the order the browser sent them.
        recorded_query: GraphQL document containing safe, deliberately formatted source text.
    """
    values = {"operationName": "ReadStatus", "variables": {"private": "private-record"}, "query": recorded_query}
    payload = {field: values[field] for field in fields}
    payload["role"] = "private-role"
    discovery = Discovery()
    discovery.add(
        {
            "request": {"url": "https://example.test/graphql", "method": "POST", "postData": {"text": json.dumps(payload)}},
            "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"data":{"status":{"ready":true}}}'}},
        }
    )

    exported_files = discovery.files("browser")
    exported_har = json.loads(exported_files["capture.har"])
    saved_request = exported_har["log"]["entries"][0]["request"]
    saved_body = saved_request["postData"]["text"]

    expected_values = {**values, "variables": {}}
    expected_body = json.dumps({field: expected_values[field] for field in fields}, ensure_ascii=False, separators=(",", ":"))
    assert saved_body == expected_body, "The saved body must use compact JSON with the observed standard fields in order."
    assert "private" not in saved_body, "The saved body must exclude private values and unrecognized fields."


@pytest.mark.parametrize("fields", [("variables", "query"), ("operationName", "variables", "query")])
def test_published_approval_body_uses_same_safe_compact_encoding(fields: tuple[str, ...]) -> None:
    """A corroborated grant saves compact sanitized JSON without resetting standard field order or presence.

    Args:
        fields: Standard body fields observed on the approval request.
    """
    declaration = {"name": "AuthorizeExpense", "document": "mutation AuthorizeExpense { authorizeExpense { confirmation_token } }", "postFields": list(fields)}
    request = {"postData": {"text": "redacted approval body"}}
    transfer = Transfer("0" * 64, "expense", "confirmation_token", "1" * 64, "2" * 64)
    capture = ApprovalCapture()
    capture.pending.append(PendingGrant("https://example.test/graphql", declaration, {}, request, "redacted approval body", transfer))
    capture.submissions[transfer] = {"3" * 64}

    capture.publish({}, {})

    expected_values = {"operationName": declaration["name"], "query": declaration["document"], "variables": {}}
    expected_body = json.dumps({field: expected_values[field] for field in fields}, ensure_ascii=False, separators=(",", ":"))
    assert request["postData"]["text"] == expected_body, "Publishing an approval must preserve the observed field order in compact JSON."
