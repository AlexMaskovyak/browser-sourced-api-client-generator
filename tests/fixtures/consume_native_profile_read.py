"""Call only installed generated methods against the website's selected profile."""

import json
import sys
from pathlib import Path

import httpx
import native_profile_client
from native_profile_client import Client
from native_profile_client.session_http import BrowserLoginTransport

endpoint, application, profile, installed = sys.argv[1:]
assert Path(native_profile_client.__file__).is_relative_to(Path(installed))
for _ in range(2):
    with BrowserLoginTransport.attach(endpoint, "POST", login_url=application, profile_directory=profile, read_from_page=True) as transport:
        print("ATTACHED", flush=True)
        input()
        with httpx.Client(transport=transport, follow_redirects=False) as http_client:
            with Client(endpoint, http_client=http_client) as client:
                result = client.list_records()
        print("CLIENT_RESULT " + json.dumps(result), flush=True)
    print("DETACHED", flush=True)
