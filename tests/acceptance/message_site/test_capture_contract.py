"""Verify that the portable capture preserves the dashboard's request and response without private values."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from .support import GeneratedApplication

if TYPE_CHECKING:
    from docker.message_site import MessageSite


def test_capture_preserves_the_message_request_and_response_without_private_values(site: MessageSite, generated_application: GeneratedApplication) -> None:
    """Check that the saved HAR keeps the dashboard's request and response while redacting private values.

    Args:
        site: Disposable dashboard with a known message and test credentials.
        generated_application: Generated project containing the HAR saved during dashboard sign-in.
    """
    # Isolate the entry for the dashboard's message API.
    capture_text = (generated_application.project_directory / "capture.har").read_text()
    capture = json.loads(capture_text)
    saved_entries = capture["log"]["entries"]
    message_entries = [entry for entry in saved_entries if urlsplit(entry["request"]["url"]).path == "/message"]
    assert len(message_entries) == 1, "Capture must retain one HAR entry for the dashboard's message request."
    request = message_entries[0]["request"]
    response = message_entries[0]["response"]
    assert request["method"] == "GET", "The dashboard message request must use GET."
    assert response["status"] == HTTPStatus.OK, "The saved message response must retain HTTP 200."
    assert response["content"]["mimeType"] == "application/json", "The saved message response must identify its JSON content."

    # Compare the saved structure with the original values used by the fixture.
    original_message = site.messages["m1"]
    original_message_id = original_message["id"]
    query_arguments = {argument["name"]: argument["value"] for argument in request["queryString"]}
    assert set(query_arguments) == {"message_id"}, "The saved query must retain only the message_id parameter."
    assert isinstance(query_arguments["message_id"], str), "The sanitized message_id must still be a string."
    assert query_arguments["message_id"] != original_message_id, "The saved query arguments must omit the original message ID."
    saved_url_query = parse_qs(urlsplit(request["url"]).query)
    assert original_message_id not in saved_url_query.get("message_id", []), "The saved request URL must omit the original message ID."

    captured_body = json.loads(response["content"]["text"])
    assert set(captured_body) == {"id", "subject"}, "The saved response body must preserve the id and subject fields."
    has_only_string_fields = all(isinstance(value, str) for value in captured_body.values())
    assert has_only_string_fields, "Both saved message fields must retain their string types."
    assert captured_body["id"] != original_message_id, "The response body must omit the original ID."
    assert captured_body["subject"] != original_message["subject"], "The response body must omit the original subject."

    # Check the complete file for private values outside the selected entry.
    for credential in site.secrets.values():
        assert credential not in capture_text, "Capture leaked a fixture credential."
    for message in site.messages.values():
        assert message["subject"] not in capture_text, "Capture leaked a message example."
