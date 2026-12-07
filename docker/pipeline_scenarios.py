"""Exercise real installed command pipes without shared application memory."""

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from fixture_site import Site
from terminal_command import Command, eventually

# Include process startup and both installed pipeline consumers in this budget.
EXTERNAL_PIPELINE_TIMEOUT_SECONDS = 60


def pipeline(commands):
    """Quote argv arrays for a real shell pipe rather than joining unsafe arguments."""
    return " | ".join(shlex.join(command) for command in commands)


def verify_external_pipeline(root: Path, *, timeout_seconds: int = EXTERNAL_PIPELINE_TIMEOUT_SECONDS) -> None:
    """Run an independent producer through the installed CLI and check its generated client.

    Args:
        root: Working directory for the generated project.
        timeout_seconds: Maximum time for the producer and both CLI commands.
    """
    executable = shutil.which("website-client")
    output = root / "external-client"
    script = pipeline(
        [
            [
                sys.executable,
                "-S",
                "/work/examples/create_discovery_manifest.py",
                "--protocol",
                "graphql",
                "--schema",
                "/work/tests/fixtures/schema.graphql",
                "--operations",
                "/work/tests/fixtures/operations.graphql",
                "--endpoint",
                "https://example.test/graphql",
            ],
            [executable, "normalize", "--input", "-"],
            [
                executable,
                "generate",
                "--manifest",
                "-",
                "--name",
                "external-client",
                "--output",
                str(output),
            ],
        ]
    )
    result = subprocess.run(
        ["/bin/bash", "-o", "pipefail", "-c", script],
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )
    assert result.returncode == 0, f"The standalone producer pipeline failed before publishing a client: {result.stderr}"
    report = json.loads(result.stdout)
    assert (
        report["lineage"]["producer"]["name"] == "standalone-example-producer"
    ), f"Expected the standalone producer in the generation report, got {report['lineage']['producer']!r}."
    assert set(report["operations"]) == {
        "GetItem",
        "CreateItem",
    }, f"The standalone schema and documents must generate GetItem and CreateItem, got {report['operations']!r}."
    assert report["operationsSha256"], "The generation report must include the SHA-256 digest of the GraphQL operations."
    assert (output / "pyproject.toml").exists(), f"Generation reported success without publishing {output / 'pyproject.toml'}."
    print(
        "PASS portable pipeline: independent stdlib producer to normalized manifest to client",
        flush=True,
    )


def verify_browser_pipeline(
    site: Site,
    root: Path,
    complete_login: Callable[[Command, Site], None],
    assert_no_credentials: Callable[[str, Site], None],
) -> None:
    """Pipe a browser capture into normalization and generation without API writes.

    Args:
        site: Disposable website used for capture.
        root: Working directory for the capture and generated project.
        complete_login: Signs in to the fixture site in the capture browser.
        assert_no_credentials: Checks command output for leaked fixture credentials.
    """
    executable = shutil.which("website-client")
    output, capture = root / "browser-pipe-client", root / "browser-pipe-capture"
    endpoint = site.url.rsplit("/", 1)[0] + "/graphql"
    identifier = "service-" + hashlib.sha256(("graphql\0" + endpoint).encode()).hexdigest()[:16]
    script = pipeline(
        [
            [
                executable,
                "discover",
                "--url",
                site.url,
                "--explore",
                "--max-pages",
                "8",
                "--max-actions",
                "12",
                "--explore-seconds",
                "20",
                "--max-probes",
                "8",
                "--emit-manifest",
                "--output",
                str(capture),
                "--browser",
                "chromium",
                "--browser-path",
                "/work/docker/test-chromium.sh",
            ],
            [executable, "normalize", "--input", "-"],
            [
                executable,
                "generate",
                "--manifest",
                "-",
                "--service",
                identifier,
                "--name",
                "browser-pipe-client",
                "--output",
                str(output),
            ],
        ]
    )
    site.exploration = True
    site.introspection_disabled = True
    writes_before = site.api_writes
    command = Command(site, executable="/bin/bash", args=["-o", "pipefail", "-c", script])
    try:
        eventually(command.ready)
        command.connect()
        complete_login(command, site)
        os.write(command.terminal, b"\n")
        assert command.wait() == 0, f"The browser capture pipeline must finish and publish the client: {command.output}"
        command.cleanup_verified()
        assert_no_credentials(command.output, site)
        report = json.loads((output / "generation.json").read_text())
        assert (
            report["generationMode"] == "operation-documents"
        ), f"Expected operation-only generation with introspection disabled, got {report['generationMode']!r}."
        assert report["schemaValidated"] is False, "The CLI must report that it could not validate against a GraphQL schema."
        assert (
            report["lineage"]["service"]["id"] == identifier
        ), f"Expected the generation report to select {identifier}, got {report['lineage']['service']['id']}."
        assert report["lineage"]["sourceManifests"], "The piped capture must appear in the generation report."
        assert site.api_writes == writes_before, f"Browser capture must leave the site write count at {writes_before}, got {site.api_writes}."
        assert (capture / "manifest.json").exists(), f"Discovery must save {capture / 'manifest.json'} even when emitting JSON to stdout."
        print(
            "PASS portable pipeline: real browser login through stdout/stdin to generated client",
            flush=True,
        )
    finally:
        command.stop()
        site.exploration = False
        site.introspection_disabled = False
