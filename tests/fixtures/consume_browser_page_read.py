"""Call the installed generated read and pause while its original page is inspected."""

import json
import sys

import httpx
from page_read_client import Client
from page_read_client.session_http import BrowserLoginTransport

endpoint, application = sys.argv[1:]
with BrowserLoginTransport(endpoint, "POST", login_url=application, browser="chromium", browser_path="/work/docker/test-chromium.sh") as transport:
    with httpx.Client(transport=transport, follow_redirects=False) as http_client:
        with Client(endpoint, http_client=http_client) as client:
            try:
                result = {"ok": True, "data": client.read_status()}
            except Exception as error:
                result = {"ok": False, "errorType": type(error).__name__}
            print("CLIENT_RESULT " + json.dumps(result), flush=True)
            input("Inspect the original page, then press Enter here to close.\n")
