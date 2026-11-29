"""Use an installed generated shell against disposable HTTPS records after a single MFA."""

import json
import os
import shutil
from contextlib import contextmanager
from pathlib import Path
from tempfile import gettempdir

import pytest
import test_automatic_cli_login
from test_automatic_cli_login import DOCKER_CHROMIUM

installed_records_cli = test_automatic_cli_login.installed_records_cli

pytestmark = pytest.mark.skipif(not DOCKER_CHROMIUM.is_file(), reason="Requires the Docker Chromium test container")


def test_installed_shell_keeps_one_session_for_ordered_reads(installed_records_cli, tmp_path):
    """Open the generated shell with no flags and reuse the finished browser session for current records."""
    site, executable = installed_records_cli
    first = [{"id": "first-z"}, {"id": "first-a"}]
    second = [{"id": "second-b"}, {"id": "second-a"}, {"id": "second-c"}]

    with open_shell(executable, site, tmp_path) as command:
        assert len(site.api_receipts) == 1, "The shell must wait for a command before its first direct read"
        assert "ReadRecords" in enter(command, "list")
        description = enter(command, "describe ReadRecords")
        assert description.count("ReadRecords") > 1, "Describe must print details beyond the echoed command"
        assert len(site.api_receipts) == 1, "Inspecting an operation must not issue any direct API request"

        site.records = first
        first_result = read_result(enter(command, "run ReadRecords"))
        site.records = second
        second_result = read_result(enter(command, "run ReadRecords"))
        os.write(command.terminal, b"exit\n")
        assert command.wait() == 0, command.output

        assert first_result == first
        assert second_result == second
        assert [receipt["ids"] for receipt in site.api_receipts] == [
            ["during-session-capture"],
            [record["id"] for record in first],
            [record["id"] for record in second],
        ]
        assert_requests(site, direct_count=2)


@pytest.mark.parametrize("status", [401, 403])
def test_installed_shell_expires_without_replay(installed_records_cli, tmp_path, status):
    """After its first successful read, the shell ends when the next read rejects its session."""
    site, executable = installed_records_cli

    with open_shell(executable, site, tmp_path) as command:
        assert read_result(enter(command, "run ReadRecords")) == site.after_sample
        site.direct_status = status
        os.write(command.terminal, b"run ReadRecords\nrun ReadRecords\n")

        assert command.wait() != 0, command.output
        assert "session expired" in command.output.lower()
        assert_requests(site, direct_count=2)


def test_installed_shell_does_not_follow_a_redirect(installed_records_cli, tmp_path):
    """A direct read receiving HTTP 307 sends no request to the redirect destination and never retries."""
    site, executable = installed_records_cli

    with open_shell(executable, site, tmp_path) as command:
        site.direct_status = 307
        start = len(command.output)
        os.write(command.terminal, b"run ReadRecords\n")
        wait_for_prompt_or_exit(command, start)
        assert "redirect" in command.output[start:].lower() or "307" in command.output[start:]
        if command.status is None:
            os.write(command.terminal, b"exit\n")
            assert command.wait() == 0, command.output
        assert_requests(site, direct_count=1)


@contextmanager
def open_shell(executable, site, tmp_path):
    """Create an isolated home and drive the password and MFA forms without entering terminal input."""
    from terminal_command import Command, eventually

    runtime_home = tmp_path / "runtime-home"
    shutil.copytree(tmp_path / ".pki", runtime_home / ".pki")
    browser_bin = runtime_home / "bin"
    browser_bin.mkdir()
    for name in ("google-chrome", "chromium"):
        (browser_bin / name).symlink_to(DOCKER_CHROMIUM)
    environment = {
        "HOME": str(runtime_home),
        "PATH": str(browser_bin) + os.pathsep + os.environ["PATH"],
        "SSL_CERT_FILE": str(tmp_path / "ca.crt"),
    }
    command = Command(site, executable=str(executable), args=["shell"], env=environment)
    try:
        eventually(lambda: browser_open_or_exited(command))
        assert command.status is None, "The installed shell exited before opening Chrome:\n" + command.output
        command.connect()
        command.fill('input[name="username"]', site.secrets["username"])
        command.fill('input[name="password"]', site.secrets["password"])
        command.click()
        command.fill('input[name="code"]', site.secrets["code"])
        command.pump()
        assert not shell_prompt(command.output), "The shell accepted commands before MFA"
        assert site.api_receipts == [] and site.record_visits == 0
        command.click()

        wait_for_prompt_or_exit(command, 0)
        assert command.status is None, "The installed shell exited before displaying its prompt:\n" + command.output
        command.cleanup_verified()
        yield command

        command.cleanup_verified()
        assert set(command.baseline) == set(command.profile.parent.glob("website-client-browser-*"))
        secrets = [*site.secrets.values(), site.session_context]
        assert all(secret not in command.output for secret in secrets), "The shell exposed session data in the terminal"
        for path in runtime_home.rglob("*"):
            if path.is_file() and not path.is_symlink():
                value = path.read_bytes()
                assert all(secret.encode() not in value for secret in secrets), "The shell retained session data on disk"
    finally:
        command.stop()


def browser_open_or_exited(command):
    """Report browser discovery or early CLI exit so an unknown shell command fails immediately."""
    command.pump()
    profiles = set(Path(gettempdir()).glob("website-client-browser-*"))
    return command.status is not None or any((profile / "DevToolsActivePort").is_file() for profile in profiles - command.baseline)


def enter(command, line):
    """Enter one command and return its response through the next prompt."""
    start = len(command.output)
    os.write(command.terminal, (line + "\n").encode())
    wait_for_prompt_or_exit(command, start)
    assert command.status is None, command.output[start:]
    return command.output[start:]


def wait_for_prompt_or_exit(command, start):
    """Wait for a fresh shell prompt or record that the child exited."""
    from terminal_command import eventually

    def ready():
        """Drain the terminal and observe the next complete prompt or exit."""
        command.pump()
        return command.status is not None or shell_prompt(command.output[start:])

    eventually(ready)


def shell_prompt(output):
    """Recognize the interactive command prompt at the end of terminal output."""
    return output.endswith("> ")


def read_result(output):
    """Read the records from the JSON printed in response to one shell command."""
    document_start = output.index("{")
    value, _ = json.JSONDecoder().raw_decode(output[document_start:])
    return value["records"]


def assert_requests(site, direct_count):
    """Check exact sign-in and endpoint calls against the backend's request log."""
    assert site.counts == {"password": 1, "mfa": 1, "app": 1}
    assert site.record_visits == 1
    assert site.api_writes == 0
    assert site.redirect_requests == []
    native, *direct = site.api_receipts
    assert native["browser"] and native["authorized"]
    assert len(direct) == direct_count
    assert all(not read["browser"] and read["authorized"] for read in direct)
    assert all(read["body"] == native["body"] for read in direct)
