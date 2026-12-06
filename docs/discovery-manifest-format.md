# Discovery manifest format

Write a discovery manifest when your tool needs to pass API definitions or
browser observations to the generator. A manifest is a JSON file containing
those documents, their content hashes and the API each document belongs to.
Follow [the pipeline guide](discovery-pipeline.md) to use an existing manifest.

## See how a GraphQL API points to its definitions

The [sample GraphQL query](../tests/fixtures/operations.graphql) uses the
[sample schema](../tests/fixtures/schema.graphql). The example producer stores the
two files as separate entries in `artifacts`, then adds one entry to `services`
for `https://api.example.com/graphql`. That entry points to the schema through
`schemaArtifact` and the query document through `operationArtifacts`. Each
reference uses the ID of a stored document, so the API and its definitions still
match after you move the manifest.

Generate and inspect this example by following the
[standard-library producer example](discovery-pipeline.md#connect-a-different-producer).

## Version 1 fields

The package validates manifest structure against
[`discovery-bundle-v1.schema.json`](../src/website_client/schemas/discovery-bundle-v1.schema.json).
The reader rejects unknown versions and fields. It also checks hashes,
references, dependency cycles and byte limits. Normalization checks API definitions
before generation.

| Field | Meaning |
| --- | --- |
| `format` | Exactly `website-client-discovery`. |
| `version` | Integer `1`. |
| `stage` | `discovery` or `normalized`. Generation revalidates either stage. |
| `producer` | `name` and `version` reported by the tool that wrote the file. |
| `createdAt` | ISO 8601 timestamp including timezone. |
| `artifacts` | Stored documents with complete UTF-8 content, kind, ID, hash and source details. |
| `services` | API endpoint, protocol and explicitly associated artifact IDs. |
| `sourceBundles` | Input manifest digests, source tools and creation times. |
| `normalization` | Policy version, IDs of API documents without an assigned service, and limitations. |

Each stored document is called an `artifact` in the exchange format. It has
`id`, `name`, `kind`, `content`, `sha256` and `provenance`, which records its sources.
Kinds are `report`, `har`, `openapi`, `graphql-schema` and `graphql-operations`.
The hash is lowercase SHA-256 of the exact UTF-8 `content` bytes. Artifact IDs must
be unique; names need not be unique across producers. Ambiguous name selection
requires the artifact ID. Provenance records `source`, `locations`, `derivedFrom`
artifact IDs and `producers`. Preserve originals when adding derived documents.

A service has `id`, `protocol` (`openapi` or `graphql`), `endpoint`,
`schemaArtifact`, `operationArtifacts` and `confidence`. `schemaArtifact` may be
null for operation-document generation. A complete schema is optional.
Assign each GraphQL operation document to the endpoint that accepts it. The
default service ID is `service-` followed by the
first 16 hexadecimal characters of SHA-256 of `protocol + "\0" + endpoint`.
The endpoint is canonical HTTPS, with a lowercase authority and `/` for an empty
path; the default `:443` port, query values, embedded credentials and fragments
are excluded. Captured numeric or identity path segments may be templates. If
the generated command requires `--url`, supply its real API address rather than
using a template as the address.

Confidence is `published`, `external`, `observed`, `declared` or `inferred`.
It describes the source of the API definition. A form report can record fields
and a blocked request before the server receives any write.

## Normalization and selection

Normalization parses operation documents, resolves their fragments and variables,
and validates operations against a schema when one is assigned. An operation
document assigned to its service can support generation by itself. A complete
schema adds validation and generated input and response models. Conflicting
definitions block that service. Assign documents with `normalize --bind-schema`
or `--bind-operations` when the source tool cannot supply the association.

Services become `ready`, `review_required` or `blocked`, with issues and operation
names. Inferred OpenAPI needs `--allow-inferred` at generation. Published schemas
supersede inferred samples for the same service; superseded evidence is retained.
Generation automatically selects a single ready service and records other
services and unassigned documents in `generation.json`. Multiple ready services
require `--service`. To verify that the generated client works against the
service, follow [the verification guidance](../README.md#verify-behavior-against-the-service).

Merge at most 20 inputs with repeated `normalize --input` arguments. Matching
service IDs must describe the same protocol and endpoint. Missing schemas can be
filled. Conflicting published schemas, conflicting inferred schemas or colliding
IDs stop the merge. You can normalize an already normalized manifest again.

## Integrity and limits

Manifest digests use `website-client-canonical-json-v1`: sorted object keys,
two-space indentation, unescaped Unicode, standard JSON values and one final
newline, encoded as UTF-8. Array order is preserved. Artifact hashes always cover
their original exact content. `generation.json` records the selected service,
parent manifest hashes, raw and normalized schema hashes, operation artifact hashes
and the operation document actually passed to the code generator. It does not
include private walk reports or authentication state.

Manifests are limited to 64 MiB, individual artifacts to 32 MiB, definitions and
operation documents to 8 MiB, artifacts to 500 and services to 100. Merge inputs
share the 64 MiB budget. Credentials are not part of this exchange contract.
Browser capture sanitizes its evidence; external producers are responsible for
the content they supply. Import preserves that content rather than pretending to
sanitize arbitrary third-party data. A sanitized HAR alone cannot reconstruct
schemas or frontend declarations that the full manifest preserves.
