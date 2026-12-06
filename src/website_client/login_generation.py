"""Publish a login-capable Python client independently of the browser login result."""

from __future__ import annotations

import json
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .browser import BrowserError, origin
from .generation import generate_openapi_client

if TYPE_CHECKING:
    from .page_link import PageLink


FileIdentity = tuple[int, int, int, int, int]
ProjectSnapshot = dict[Path, FileIdentity]


def default_login_output() -> Path:
    """Create the default parent directory and return an unused child path."""
    parent = Path.home() / "website-clients"
    parent.mkdir(mode=0o700, exist_ok=True)
    return parent / f"login-{uuid4().hex}"


def generate_login_client(
    url: str,
    output: Path,
    *,
    link: PageLink | None = None,
    definition: dict[str, Any] | None = None,
    evidence: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Write a login-capable SDK and include any discovered reads and files.

    Args:
        url: Website login address. Only its HTTPS origin can enter the package.
        output: New directory for the generated project.
        link: Optional dashboard link to expose as an HTML read.
        definition: Optional OpenAPI definition for the observed JSON reads.
        evidence: Optional filename-to-text mapping for sanitized capture files.

    Returns:
        The generator report with package details and its delivered operation names.

    Raises:
        BrowserError: A capture filename is invalid or would replace a generated file.
    """
    definition = (
        json.loads(json.dumps(definition))
        if definition is not None
        else {
            "openapi": "3.0.3",
            "info": {"title": "Login client", "version": "1.0.0"},
            "paths": link.openapi_paths() if link else {},
        }
    )
    if link is not None:
        for path, methods in link.openapi_paths().items():
            definition["paths"].setdefault(path, methods)
        if definition["paths"][link.path]["get"].get("operationId") != "read_linked_page":
            link = None
    report = generate_openapi_client(
        output,
        "login-client",
        json.dumps(definition),
        website=_website_default(url),
        linked_page=link.path if link else None,
    )
    for name, text in (evidence or {}).items():
        if Path(name).name != name:
            raise BrowserError("Invalid capture evidence filename.")
        path = output / name
        if path.exists():
            raise BrowserError("Capture evidence would replace a generated file.")
        path.write_text(text)
        path.chmod(0o600)
    return report


def _website_default(url: str) -> str | None:
    """Return the HTTPS origin to embed, or None when the URL is invalid.

    Args:
        url: Supplied sign-in address, which may have a path or query.
    """
    try:
        host, port = origin(url)
    except BrowserError:
        # Keep a retry client even for a malformed URL. Never embed that input.
        return None
    hostname = f"[{host}]" if ":" in host else host
    return f"https://{hostname}" + (f":{port}" if port != 443 else "")


def project_snapshot(directory: Path) -> ProjectSnapshot:
    """Describe the published tree so an upgrade can detect local edits.

    Args:
        directory: Root of the generated project.

    Returns:
        Relative paths mapped to device, inode, file mode, size in bytes and
        modification time in nanoseconds. Symlinks contribute their own metadata.
    """
    snapshot: ProjectSnapshot = {}
    for path in (directory, *directory.rglob("*")):
        info = path.lstat()
        snapshot[path.relative_to(directory)] = (
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_size,
            info.st_mtime_ns,
        )
    return snapshot


def upgrade_login_client(
    url: str,
    output: Path,
    link: PageLink | None,
    initial: ProjectSnapshot,
    *,
    definition: dict[str, Any] | None = None,
    evidence: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Stage the complete client before replacing this run's login-only package.

    Args:
        url: Website login address to build into the package.
        output: Existing login package directory to replace.
        link: Optional dashboard link to expose as an HTML read.
        initial: Snapshot taken before presenting the browser for sign-in.
        definition: Optional OpenAPI definition for the observed JSON reads.
        evidence: Optional filename-to-text mapping for sanitized capture files.

    Returns:
        The generation report for the replacement package.

    Raises:
        BrowserError: The package changed after the snapshot or generation
            rejected an input.
        OSError: A filesystem operation failed while staging or replacing the
            package. The previous project is restored when possible.
    """
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".linked-client-") as stage:
        linked = Path(stage) / "client"
        report = generate_login_client(url, linked, link=link, definition=definition, evidence=evidence)
        if project_snapshot(output) != initial:
            raise BrowserError("The login client changed during sign-in. Retry in a new directory.")

        # Keep the original outside staging so even a failed restoration leaves it recoverable.
        previous = output.with_name(f".login-backup-{uuid4().hex}")
        output.rename(previous)
        try:
            linked.rename(output)
        except BaseException:
            if not output.exists():
                previous.rename(output)
            raise
        shutil.rmtree(previous)
        return report
