"""Read bounded UTF-8 inputs and write exclusive files or JSON stdout."""

import json
import os
import sys
from os import PathLike
from pathlib import Path
from typing import Any, NoReturn

from ..browser import BrowserError
from .model import MAX_BUNDLE_BYTES, encoded
from .records import Manifest


def read_text(source: str | PathLike[str], limit: int = MAX_BUNDLE_BYTES) -> str:
    """Read a bounded UTF-8 input.

    Args:
        source: Input path, directory containing `manifest.json`, or `-` for stdin.
        limit: Maximum number of bytes to accept.

    Returns:
        The decoded text exactly as read, including any trailing newline. An
        input containing zero bytes returns an empty string.

    Raises:
        BrowserError: The source cannot be read as UTF-8 within the size limit.
    """
    try:
        if str(source) == "-":
            if sys.stdin.isatty():
                raise BrowserError("Pipe input to stdin or provide a file path.")
            data = sys.stdin.buffer.read(limit + 1)
        else:
            path = Path(source).expanduser()
            if path.is_dir():
                path /= "manifest.json"
            with path.open("rb") as stream:
                data = stream.read(limit + 1)
        if len(data) > limit:
            raise BrowserError("Input exceeds its size limit.")
        return data.decode("utf-8")
    except BrowserError:
        raise
    except Exception:
        raise BrowserError("Input could not be read. Supply a UTF-8 file, a manifest directory, or '-'.") from None


def read_manifest(source: str | PathLike[str], limit: int = MAX_BUNDLE_BYTES) -> Manifest:
    """Parse and validate a discovery manifest from JSON.

    Args:
        source: Input path, directory containing `manifest.json`, or `-` for stdin.
        limit: Maximum encoded size of the input in bytes.

    Returns:
        A validated Manifest with source metadata, service records, and
        documents. A service can refer to documents by ID. The manifest can
        also contain reports or other documents that no service references.

    Raises:
        BrowserError: The input cannot be read or fails JSON or manifest validation.
    """
    try:
        value = json.loads(
            read_text(source, limit),
            parse_constant=reject_constant,
            object_pairs_hook=unique_object,
        )
    except BrowserError:
        raise
    except Exception:
        raise BrowserError("Supply a valid JSON discovery bundle.") from None
    return Manifest.from_dict(value)


def read_bundle(source: str | PathLike[str], limit: int = MAX_BUNDLE_BYTES) -> dict[str, Any]:
    """Return a validated manifest as a JSON-compatible dictionary for legacy callers.

    Args:
        source: Input path, directory containing `manifest.json`, or `-` for stdin.
        limit: Maximum encoded size of the input in bytes.

    Returns:
        The validated manifest as a dictionary using the public JSON fields.
        `services` lists API records, and `artifacts` lists stored documents such
        as definitions and reports. Either list can be empty.
    """
    return read_manifest(source, limit).to_dict()


def reject_constant(_value: str) -> NoReturn:
    """Raise ValueError when the JSON parser encounters a nonstandard constant.

    Args:
        _value: Rejected token, such as NaN or Infinity.
    """
    raise ValueError("Non-standard JSON constant")


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build one JSON object while rejecting duplicate member names.

    Args:
        pairs: Key and decoded value pairs from the JSON decoder in source order.

    Returns:
        A dictionary keyed by the JSON member names in source order. Each name
        maps to its original decoded value. An empty pair list returns an empty
        dictionary.

    Raises:
        ValueError: The source lists a key more than once.
    """
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def write_bundle(value: object, output: str | PathLike[str] = "-") -> None:
    """Validate manifest data from a legacy caller, then write canonical JSON.

    Args:
        value: JSON-compatible data to validate as a versioned manifest.
        output: New private file path or `-` for stdout.
    """
    write_manifest(Manifest.from_dict(value), output)


def write_manifest(manifest: Manifest, output: str | PathLike[str] = "-") -> None:
    """Write canonical JSON to stdout or create a new private file.

    Args:
        manifest: Validated manifest to serialize.
        output: New path in an existing directory, or `-` for stdout.

    Raises:
        BrowserError: The manifest has the wrong type or the file cannot be created.
    """
    if type(manifest) is not Manifest:
        raise BrowserError("Output requires a validated Manifest record.")
    text = encoded(manifest.to_dict())
    if str(output) == "-":
        sys.stdout.write(text)
        return
    try:
        descriptor = os.open(Path(output).expanduser(), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
    except Exception:
        raise BrowserError("Bundle output must be a new file in an existing directory.") from None
