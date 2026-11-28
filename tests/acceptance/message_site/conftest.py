"""Provide a disposable site and generator output to each acceptance stage."""

import ssl
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from .support import BROWSER_PATH, GeneratedApplication, run_browser_sign_in


@pytest.fixture
def site(tmp_path, monkeypatch, request):
    """Serve an isolated HTTPS dashboard with a unique message subject for leak checks."""
    if not Path("/work/docker/test-chromium.sh").is_file():
        pytest.skip("Requires the installed-wheel Chromium test container")
    monkeypatch.syspath_prepend("/work/docker")
    from message_site import MessageSite
    from test_login import assert_container_environment

    assert_container_environment()
    monkeypatch.setenv("HOME", str(tmp_path))
    scenario = getattr(request, "param", "baseline")
    assert scenario in {"baseline", "gzip", "operation", "parent_domain_cookie"}
    message_site = MessageSite(
        tmp_path,
        query_parameter="operation" if scenario == "operation" else "message_id",
        gzip_json=scenario == "gzip",
        parent_domain_cookie=scenario == "parent_domain_cookie",
    )
    message_site.messages["m1"]["subject"] = f"Private subject canary {uuid4()}"
    try:
        yield message_site
    finally:
        message_site.close()


@pytest.fixture
def http_client(site, tmp_path):
    """Yield a client that trusts the fixture certificate for direct backend checks."""
    trust = ssl.create_default_context(cafile=str(tmp_path / "ca.crt"))
    with httpx.Client(base_url=site.url.rsplit("/", 1)[0], verify=trust) as client:
        yield client


@pytest.fixture
def signed_in_client(site, http_client):
    """Fixture controls authenticate separately from all browser acceptance work."""
    password_response = http_client.post("/login", data={key: site.secrets[key] for key in ("username", "password")})
    assert password_response.status_code == 303
    assert password_response.headers["location"] == "/mfa"
    mfa_response = http_client.post("/mfa", data={"code": site.secrets["code"]})
    assert mfa_response.status_code == 303
    assert mfa_response.headers["location"] == "/app"
    return http_client


@pytest.fixture
def generated_application(site, tmp_path):
    """Run the generator through browser sign-in and return its package and session paths."""
    project = tmp_path / "message-client"
    profile = tmp_path / "private-runtime-profile"
    arguments = [
        "login",
        "--url",
        site.url,
        "--output",
        str(project),
        "--profile",
        str(profile),
    ]
    generated = run_browser_sign_in(
        site,
        arguments,
        environment={"WEBSITE_CLIENT_BROWSER_PATH": BROWSER_PATH},
    )
    assert generated["clientGenerated"] is True
    return GeneratedApplication(project, profile)
