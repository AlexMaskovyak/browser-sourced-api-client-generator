"""Check that each collected test explains the behavior it proves."""

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest


def pytest_collection_modifyitems(items):
    """Report each undocumented test once, even when it has several parameter sets."""
    undocumented_tests = set()
    for item in items:
        if isinstance(item, pytest.Function) and not (item.obj.__doc__ or "").strip():
            undocumented_tests.add(f"{item.parent.nodeid}::{item.originalname}")

    if undocumented_tests:
        cases = "\n".join(sorted(undocumented_tests))
        raise pytest.UsageError("Add a docstring describing the scenario and expected outcome for each test below.\n" + cases)


@pytest.fixture
def forbid_playwright_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], dict[str, str]]]:
    """Provide a guard to activate after Chrome exits and detect any attempted Playwright startup.

    Args:
        tmp_path: Workspace for the failed driver invocation marker.
        monkeypatch: Restores driver environment variables after the test.
    """
    driver = tmp_path / "reject-playwright-driver"
    marker = tmp_path / "playwright-started"
    driver.write_text('#!/bin/sh\nprintf "%s\n" "Playwright started" > "$PLAYWRIGHT_TEST_MARKER"\nexit 79\n')
    driver.chmod(0o700)

    def activate() -> dict[str, str]:
        """Return and apply the driver guard settings for subsequent installed processes."""
        guard_environment = {"PLAYWRIGHT_NODEJS_PATH": str(driver), "PLAYWRIGHT_TEST_MARKER": str(marker)}
        for name, value in guard_environment.items():
            monkeypatch.setenv(name, value)
        return guard_environment

    yield activate

    assert not marker.exists(), "A saved-session read attempted to start the Playwright driver."
