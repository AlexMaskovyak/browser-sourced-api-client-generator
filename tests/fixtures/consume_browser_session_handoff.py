"""Use only the installed package to capture session context and read a changed backend."""

import json
import sys
from pathlib import Path

import httpx
import native_profile_client
from native_profile_client import Client
from native_profile_client.session_http import BrowserSessionHandoff

endpoint, application, profile, installed = sys.argv[1:]
assert Path(native_profile_client.__file__).is_relative_to(Path(installed))
body = json.dumps({"operationName": "ListRecords", "query": "query ListRecords { records { id } }\n", "variables": {}}, separators=(",", ":")).encode()
transport = BrowserSessionHandoff.capture(endpoint=endpoint, login_url=application, profile_directory=profile, body=body)
assert isinstance(transport, httpx.BaseTransport)
print("CAPTURED", flush=True)
input()
with httpx.Client(transport=transport, follow_redirects=False) as http_client:
    with Client(endpoint, http_client=http_client) as client:
        result = client.list_records()
print("CLIENT_RESULT " + json.dumps(result), flush=True)
