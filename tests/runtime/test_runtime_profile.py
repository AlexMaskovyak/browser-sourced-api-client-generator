"""Saved browser profiles retain only cookies that can authenticate the service host."""

import pytest

from website_client.runtime_profile import ProfileStore


@pytest.mark.parametrize(
    ("service_host", "cookie_domain", "retained"),
    [
        ("app.fixture.test", "app.fixture.test", True),
        ("app.fixture.test", ".app.fixture.test", True),
        ("app.fixture.test", ".fixture.test", True),
        ("app.fixture.test", "fixture.test", False),
        ("app.fixture.test", ".unrelated.test", False),
        ("app.fixture.test", ".otherfixture.test", False),
        ("app.fixture.test", ".pp.fixture.test", False),
        ("127.0.0.1", "127.0.0.1", True),
        ("127.0.0.1", ".0.0.1", False),
    ],
)
def test_saved_profile_preserves_only_matching_cookie_domains(
    tmp_path,
    service_host,
    cookie_domain,
    retained,
):
    """A saved profile keeps only cookies whose domain applies to the service hostname or IP address."""
    cookie = {
        "name": "session",
        "value": "synthetic-session",
        "domain": cookie_domain,
        "path": "/",
        "expires": -1,
        "httpOnly": True,
        "secure": True,
        "sameSite": "Lax",
    }
    with ProfileStore(f"https://{service_host}/app", tmp_path / "profile").locked() as store:
        store.save({"cookies": [cookie], "origins": []})
        actual_cookies = store.load()["cookies"]

    expected_cookies = [cookie] if retained else []
    assert actual_cookies == expected_cookies
