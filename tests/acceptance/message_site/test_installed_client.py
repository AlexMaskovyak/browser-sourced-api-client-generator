"""Consumer stage: installed public Python and CLI interfaces call the server."""

import pytest

from .support import assert_installed_read_returns_fresh_subject, assert_single_message_request, install_application, run_installed_consumer


@pytest.mark.parametrize("interface", ["python", "cli"])
@pytest.mark.parametrize("site", ["parent_domain_cookie"], indirect=True)
def test_installed_read_reuses_browser_parent_domain_cookie(
    site,
    tmp_path,
    generated_application,
    interface,
):
    """Each installed interface reuses the real browser's parent-domain cookie for one fresh read."""
    assert site.parent_domain_cookie is True
    application = install_application(generated_application, tmp_path)
    assert_installed_read_returns_fresh_subject(application, site, interface)


@pytest.mark.parametrize("interface", ["python", "cli"])
@pytest.mark.parametrize("site", ["gzip"], indirect=True)
def test_installed_read_returns_changed_gzip_json(
    site,
    tmp_path,
    generated_application,
    interface,
):
    """Each installed interface decodes real gzip JSON and returns a fresh subject after one authenticated read."""
    assert site.gzip_json is True
    application = install_application(generated_application, tmp_path)
    assert_installed_read_returns_fresh_subject(application, site, interface)


@pytest.mark.parametrize("interface", ["python", "cli"])
@pytest.mark.parametrize("site", ["operation"], indirect=True)
def test_installed_read_preserves_operation_query_argument(
    site,
    tmp_path,
    generated_application,
    interface,
):
    """Each installed interface sends the captured operation query name and returns fresh data from one authenticated read."""
    assert site.query_parameter == "operation"
    assert site.gzip_json is False
    application = install_application(
        generated_application,
        tmp_path,
        consumer_filename="consume_operation_message.py",
    )
    assert_installed_read_returns_fresh_subject(
        application,
        site,
        interface,
        query_parameter="operation",
    )


def test_installed_python_and_cli_each_return_independently_changed_server_data(
    site,
    tmp_path,
    generated_application,
):
    """Both installed interfaces return newly changed subjects through one authenticated request per call."""
    application = install_application(generated_application, tmp_path)
    for interface in ("python", "cli"):
        assert_installed_read_returns_fresh_subject(application, site, interface)


def test_installed_python_and_cli_report_missing_message_without_retry(
    site,
    tmp_path,
    generated_application,
):
    """Both installed interfaces report the backend 404 after one request without repeating login."""
    application = install_application(generated_application, tmp_path)
    login_counts = site.counts.copy()
    for interface in ("python", "cli"):
        requests_before = len(site.message_requests)

        result = run_installed_consumer(application, interface, "unknown")

        assert result.returncode != 0, result.stdout + result.stderr
        assert "404" in result.stdout + result.stderr
        backend_body = assert_single_message_request(site, requests_before, "unknown", 404, True)
        assert backend_body == {"error": "Unknown message"}
        assert site.counts == login_counts


def test_installed_python_and_cli_report_expired_auth_without_repeating_login(
    site,
    tmp_path,
    generated_application,
):
    """Both installed interfaces report expired authentication after one request without reopening login."""
    application = install_application(generated_application, tmp_path)
    site.sessions_active = False
    login_counts = site.counts.copy()
    for interface in ("python", "cli"):
        requests_before = len(site.message_requests)

        result = run_installed_consumer(application, interface, "m2")

        assert result.returncode != 0, result.stdout + result.stderr
        assert "authentication_required" in result.stdout + result.stderr
        backend_body = assert_single_message_request(site, requests_before, "m2", 401, False)
        assert backend_body == {"error": "Sign-in required"}
        assert site.counts == login_counts, "Expired authorization triggered a new sign-in."
