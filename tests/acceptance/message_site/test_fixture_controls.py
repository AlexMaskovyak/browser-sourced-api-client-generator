"""Fixture checks establish backend behavior, not generator capabilities."""

import gzip
import json

import pytest


@pytest.mark.parametrize("site", ["gzip"], indirect=True)
def test_fixture_gzip_response_contains_compressed_json_bytes(site, signed_in_client):
    """The gzip fixture sends a gzip header and actual compressed bytes that decode to the backend record."""
    with signed_in_client.stream("GET", "/message?message_id=m1") as response:
        assert response.status_code == 200
        assert response.headers["content-encoding"] == "gzip"
        wire_body = b"".join(response.iter_raw())

    assert wire_body.startswith(b"\x1f\x8b")
    assert json.loads(gzip.decompress(wire_body)) == site.messages["m1"]
    assert site.message_requests[-1]["wire_body"] == wire_body


@pytest.mark.parametrize("site", ["operation"], indirect=True)
def test_fixture_operation_argument_is_required_on_the_wire(site, signed_in_client):
    """The operation fixture accepts only its real query name and rejects the baseline message_id argument."""
    response = signed_in_client.get("/message?operation=m2")
    wrong_name_response = signed_in_client.get("/message?message_id=m2")

    assert response.status_code == 200
    assert response.json() == site.messages["m2"]
    assert wrong_name_response.status_code == 404
    assert wrong_name_response.json() == {"error": "Unknown message"}


def test_fixture_denies_messages_before_login_after_password_and_after_wrong_mfa(site, http_client):
    """Message reads remain unauthorized before login, after password entry and after an incorrect MFA code."""
    unauthenticated_response = http_client.get("/message?message_id=m1")
    assert unauthenticated_response.status_code == 401
    assert site.message_requests[-1]["authenticated"] is False

    password_response = http_client.post("/login", data={
        key: site.secrets[key] for key in ("username", "password")
    })
    assert password_response.status_code == 303
    assert password_response.headers["location"] == "/mfa"
    password_only_response = http_client.get("/message?message_id=m1")
    assert password_only_response.status_code == 401

    rejected_response = http_client.post("/mfa", data={"code": "incorrect"})
    assert rejected_response.status_code == 401
    rejected_mfa_message_response = http_client.get("/message?message_id=m1")
    assert rejected_mfa_message_response.status_code == 401
    assert site.counts == {"password": 1, "mfa": 0, "app": 0}


def test_fixture_controls_and_schema_absence(site, signed_in_client):
    """The fixture distinguishes changed, missing and expired-session reads and exposes no API schema."""
    client = signed_in_client
    original_first_message = dict(site.messages["m1"])
    site.messages["m2"]["subject"] = "Updated second fixture message"
    changed_message_response = client.get("/message?message_id=m2")
    original_message_response = client.get("/message?message_id=m1")
    missing_message_response = client.get("/message?message_id=unknown")

    assert changed_message_response.json() == site.messages["m2"]
    assert original_message_response.json() == original_first_message
    assert missing_message_response.status_code == 404
    for path in ("/openapi.json", "/swagger.json", "/api-docs", "/graphql", "/unknown"):
        missing_response = client.get(path)
        assert missing_response.status_code == 404
        assert missing_response.json() == {"error": "Not found"}
    missing_graphql_response = client.post("/graphql", json={"query": "{ __typename }"})
    missing_create_response = client.post("/items", json={"name": "Unused"})
    assert missing_graphql_response.status_code == 404
    assert missing_create_response.status_code == 404

    site.sessions_active = False
    expired_session_response = client.get("/message?message_id=m2")
    assert expired_session_response.status_code == 401
