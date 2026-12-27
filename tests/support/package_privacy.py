"""Inspect synthetic generated clients without printing private samples on failure."""

import json
from pathlib import Path
from typing import Any


def record_definition() -> dict[str, Any]:
    """Read a fresh OpenAPI fixture with one record lookup and two query parameters."""
    fixtures = Path(__file__).resolve().parents[1] / "fixtures"
    return json.loads((fixtures / "query-parameter-order.openapi.json").read_text())


def assert_project_excludes_samples(project: Path, samples: tuple[bytes, ...]) -> None:
    """Check each generated file and report only the path of a leak.

    Args:
        project: Generated project root. An empty tree fails the check.
        samples: Encoded synthetic values to exclude. Callers check unpacked wheels separately.
    """
    # Inspect ordinary files once. Wheel compression would hide matches in the raw archive.
    entries = project.rglob("*")
    files = (entry for entry in entries if entry.is_file())
    project_files = (path for path in files if path.suffix != ".whl")
    checked_file = False
    for path in project_files:
        checked_file = True
        # Never put an unchecked file name in a failure message.
        relative_name = str(path.relative_to(project))
        assert_excludes_samples(relative_name.encode(), samples, "a generated file name")
        contents = path.read_bytes()
        assert_excludes_samples(contents, samples, relative_name)
    assert checked_file, "Expected at least one generated file to inspect."


def assert_excludes_samples(contents: bytes, samples: tuple[bytes, ...], location: str) -> None:
    """Fail without disclosing which synthetic value was found.

    Args:
        contents: File bytes or captured command output.
        samples: Encoded values to search for. An empty tuple matches nothing.
        location: Safe file name or command label to display on failure.
    """
    # Keep raw bytes outside pytest's assertion diagnostics.
    sample_matches = (sample in contents for sample in samples)
    disclosed_sample = any(sample_matches)
    assert not disclosed_sample, f"Private sample appeared in {location}."
