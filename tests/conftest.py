"""Check that each collected test explains the behavior it proves."""

import pytest


def pytest_collection_modifyitems(items):
    """Report each undocumented test once, even when it has several parameter sets."""
    undocumented_tests = set()
    for item in items:
        if isinstance(item, pytest.Function) and not (item.obj.__doc__ or "").strip():
            undocumented_tests.add(f"{item.parent.nodeid}::{item.originalname}")

    if undocumented_tests:
        cases = "\n".join(sorted(undocumented_tests))
        raise pytest.UsageError(
            "Add a docstring describing the scenario and expected outcome for each test below.\n"
            + cases
        )
