"""Public operations for portable discovery manifests.

model constructs entries; validation checks the exchange contract; transport
handles files and streams; merging reconciles independently produced inputs.
"""

from . import merging, model, records, transport, validation
from .merging import merge_manifests
from .model import digest, encoded, endpoint_url, observed_endpoint, sha256
from .transport import read_manifest, read_text, write_manifest

__all__ = [
    "digest",
    "encoded",
    "endpoint_url",
    "merge_manifests",
    "merging",
    "model",
    "observed_endpoint",
    "read_manifest",
    "read_text",
    "records",
    "sha256",
    "transport",
    "validation",
    "write_manifest",
]
