# Review manifest records and fixture builders

Describe the record, construction and merge interfaces used by discovery and
normalization. Keep their serialized JSON, field validation, ordering and
merge results compatible with the current version 1 schema.

## Ownership and boundaries

`discovery_manifest/records.py` owns the typed records, their stable IDs and
their conversion to and from JSON. The packaged schema governs the JSON
format. `model.py` supplies hashing, endpoint normalization and compatibility
functions that return dictionaries. `merging.py` combines source and service
information. It constructs new records so the inputs remain available for
inspection or another merge after an error.

Keep the existing public merge arguments, the input limits of 20 manifests
and 64 MiB combined, and the producer name and version recorded by a merge.
Reject excess inputs before combining their records.

The synthetic fixture builders produce example definitions and manifests for
tests. They run without an API connection or a private account.
[The architecture guide](../ARCHITECTURE.md) explains where those records are
consumed.

## Milestones and tests

1. Trace constructor, compatibility and merge callers before editing. Explain
   when a caller supplies a record, a decoded JSON value, or a document
   identifier.
2. Annotate and document the record methods, hash and endpoint helpers, merge
   operations, and the shared fixture builders. Verify serializer and merge
   output, invalid input handling and existing call signatures.
3. Compare the public merge signatures, limit failures and recorded source
   information against the base revision. Run the manifest contract and pipeline
   tests, the contributor checker and the full Docker suite from the repository
   root. Follow [the test guide](../tests/README.md) for the Docker command.
   Complete an independent review of the diff and record the tested revision
   in the pull request.
