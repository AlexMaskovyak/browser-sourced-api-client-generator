"""Structured invocation of the pinned generation-only har2sdk dependency."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

from filelock import FileLock
from platformdirs import user_cache_path

from .browser import BrowserError

BACKEND = Path(__file__).with_name("har_backend")
VERSION = "0.6.15"
# Bound dependency setup separately from conversion so a stalled subprocess or
# concurrent installer cannot hold generation indefinitely.
MIN_NODE_MAJOR_VERSION = 20
NODE_VERSION_TIMEOUT_SECONDS = 10
DEPENDENCY_INSTALL_TIMEOUT_SECONDS = 120
INSTALL_LOCK_TIMEOUT_SECONDS = 120
CONVERSION_TIMEOUT_SECONDS = 120
MAX_CONVERTER_RESULT_BYTES = 32 * 1024 * 1024
CACHE_LOCK_HASH_CHARACTERS = 12


def _require_node(*, installing=False) -> None:
    """Require Node 20 or newer, and npm when installing the converter dependencies."""
    node_missing = not shutil.which("node")
    npm_required_but_missing = installing and not shutil.which("npm")
    if node_missing or npm_required_but_missing:
        raise BrowserError(
            "har_dependency_required: Node >=20 and npm are required for HAR inference."
        )
    version = subprocess.run(
        ["node", "--version"],
        capture_output=True,
        text=True,
        timeout=NODE_VERSION_TIMEOUT_SECONDS,
    )
    try:
        major = int(version.stdout.strip().lstrip("v").split(".")[0])
    except ValueError:
        major = 0
    if version.returncode or major < MIN_NODE_MAJOR_VERSION:
        raise BrowserError(
            "har_dependency_required: Node >=20 is required for HAR inference."
        )


def backend_module() -> Path:
    """Locate the pinned converter, installing only its locked generation dependencies."""
    configured = os.environ.get("WEBSITE_CLIENT_HAR_BACKEND")
    _require_node(installing=not configured)
    if configured:
        root = Path(configured)
        module = root / "node_modules" / "har2sdk" / "dist" / "index.js"
        try:
            package = json.loads((module.parents[1] / "package.json").read_text())
        except (OSError, ValueError):
            raise BrowserError(
                "har_dependency_required: configured har2sdk is unavailable."
            ) from None
        if package.get("version") != VERSION or not module.is_file():
            raise BrowserError(
                "har_dependency_required: configured har2sdk version is incorrect."
            )
        return module
    lock = (BACKEND / "package-lock.json").read_bytes()
    cache = user_cache_path("website-client") / (
        "har2sdk-" + VERSION + "-"
        + hashlib.sha256(lock).hexdigest()[:CACHE_LOCK_HASH_CHARACTERS]
    )
    cache.mkdir(parents=True, exist_ok=True)
    with FileLock(cache / "install.lock", timeout=INSTALL_LOCK_TIMEOUT_SECONDS):
        module = cache / "node_modules" / "har2sdk" / "dist" / "index.js"
        if not (cache / ".installed").exists():
            for name in ("package.json", "package-lock.json"):
                shutil.copyfile(BACKEND / name, cache / name)
            result = subprocess.run(
                ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
                cwd=cache,
                capture_output=True,
                timeout=DEPENDENCY_INSTALL_TIMEOUT_SECONDS,
            )
            if result.returncode or not module.is_file():
                raise BrowserError("har_dependency_install_failed")
            (cache / ".installed").write_text(VERSION)
        return module


def infer_har(safe_har: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Accept sanitized HAR text only; raw input never becomes an intermediate file."""
    module = backend_module()
    with tempfile.TemporaryDirectory(prefix="website-client-har-") as directory:
        root = Path(directory)
        capture_path = root / "safe.har"
        result_path = root / "result.json"
        capture_path.write_text(safe_har)
        result = subprocess.run(
            [
                "node",
                str(BACKEND / "convert.mjs"),
                str(module),
                str(capture_path),
                str(result_path),
            ],
            capture_output=True,
            timeout=CONVERSION_TIMEOUT_SECONDS,
        )
        if result.returncode:
            raise BrowserError("har_inference_failed")
        conversion = _read_converter_result(result_path)
        # Diagnostics are structured but may contain data-derived snippets. Keep counts,
        # never tainted samples or masked previews, in the portable report.
        return conversion["openapi"], {
            "backend": "har2sdk",
            "version": VERSION,
            "warnings": [
                {"reason": "upstream_inference_warning"} for _ in conversion["warnings"]
            ],
            "leaks": [{"reason": "upstream_leak_detected"} for _ in conversion["leaks"]],
        }


def _read_converter_result(result_path: Path) -> dict[str, Any]:
    """Check the file size before loading the external converter's JSON into memory."""
    if not result_path.is_file() or result_path.stat().st_size > MAX_CONVERTER_RESULT_BYTES:
        raise BrowserError("har_inference_failed")

    try:
        conversion = json.loads(result_path.read_bytes())
    except ValueError:
        raise BrowserError("har_inference_invalid_result") from None

    if not isinstance(conversion, dict):
        raise BrowserError("har_inference_invalid_result")
    has_contract = isinstance(conversion.get("openapi"), dict)
    has_diagnostics = isinstance(conversion.get("warnings"), list) and isinstance(
        conversion.get("leaks"), list
    )
    if not (has_contract and has_diagnostics):
        raise BrowserError("har_inference_invalid_result")
    return conversion
