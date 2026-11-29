"""Save sanitized GraphQL POSTs with standard compact browser JSON encoding."""

import json

import pytest

from website_client.discovery import Discovery
from website_client.graphql_approvals import ApprovalCapture, PendingGrant, Transfer

QUERY = "query  ReadStatus { status { ready } }\n"


@pytest.mark.parametrize("fields", [("query",), ("variables", "query"), ("operationName", "variables", "query")])
def test_saved_graphql_body_is_compact_and_keeps_standard_fields(fields):
    """A saved safe GraphQL body keeps standard field order and removes observed variable values."""
    values = {"operationName": "ReadStatus", "variables": {"private": "private-record"}, "query": QUERY}
    payload = {field: values[field] for field in fields}
    payload["role"] = "private-role"
    discovery = Discovery()
    discovery.add(
        {
            "request": {"url": "https://example.test/graphql", "method": "POST", "postData": {"text": json.dumps(payload)}},
            "response": {"status": 200, "content": {"mimeType": "application/json", "text": '{"data":{"status":{"ready":true}}}'}},
        }
    )

    saved_body = json.loads(discovery.files("browser")["capture.har"])["log"]["entries"][0]["request"]["postData"]["text"]

    expected_values = {**values, "variables": {}}
    expected_body = json.dumps({field: expected_values[field] for field in fields}, ensure_ascii=False, separators=(",", ":"))
    assert saved_body == expected_body
    assert "private" not in saved_body


@pytest.mark.parametrize("fields", [("variables", "query"), ("operationName", "variables", "query")])
def test_published_approval_body_uses_same_safe_compact_encoding(fields):
    """A corroborated grant saves compact sanitized JSON without resetting standard field order or presence."""
    declaration = {"name": "AuthorizeExpense", "document": "mutation AuthorizeExpense { authorizeExpense { confirmation_token } }", "postFields": list(fields)}
    request = {"postData": {"text": "redacted approval body"}}
    transfer = Transfer("0" * 64, "expense", "confirmation_token", "1" * 64, "2" * 64)
    capture = ApprovalCapture()
    capture.pending.append(PendingGrant("https://example.test/graphql", declaration, {}, request, "redacted approval body", transfer))
    capture.submissions[transfer] = {"3" * 64}

    capture.publish({}, {})

    expected_values = {"operationName": declaration["name"], "query": declaration["document"], "variables": {}}
    expected_body = json.dumps({field: expected_values[field] for field in fields}, ensure_ascii=False, separators=(",", ":"))
    assert request["postData"]["text"] == expected_body
