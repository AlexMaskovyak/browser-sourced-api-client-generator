"""Use an installed client with an already-open synthetic Chrome session."""

import json
import sys
from pathlib import Path

import httpx
import page_read_client
from page_read_client import Client
from page_read_client.session_http import BrowserLoginTransport

endpoint, application, profile, installed = sys.argv[1:]
assert Path(page_read_client.__file__).is_relative_to(Path(installed))
with BrowserLoginTransport.attach(endpoint, "POST", login_url=application, profile_directory=profile) as transport:
    print("ATTACHED", flush=True)
    input()
    with httpx.Client(transport=transport, follow_redirects=False) as http_client:
        with Client(endpoint, http_client=http_client) as client:
            result = client.read_status()
    print("CLIENT_RESULT " + json.dumps(result), flush=True)
print("DETACHED", flush=True)
