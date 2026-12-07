"""Public operations for portable discovery manifests.

model constructs entries; validation checks the exchange contract; transport
handles files and streams; merging reconciles independently produced inputs.
"""

from . import merging, model, records, transport, validation
from .merging import merge_bundles, merge_manifests
from .model import artifact, digest, encoded, endpoint_url, new_bundle, observed_endpoint, service, sha256
from .transport import read_bundle, read_manifest, read_text, write_bundle, write_manifest
from .validation import validate_bundle

__all__ = [
    "artifact",
    "digest",
    "encoded",
    "endpoint_url",
    "merge_bundles",
    "merge_manifests",
    "merging",
    "model",
    "new_bundle",
    "observed_endpoint",
    "read_bundle",
    "read_manifest",
    "read_text",
    "records",
    "service",
    "sha256",
    "transport",
    "validate_bundle",
    "validation",
    "write_bundle",
    "write_manifest",
]
