# Discovery manifest format

Use this reference when writing a tool that supplies discovery results to the
generator. For installation, commands and recovery, start with
[the pipeline guide](discovery-pipeline.md). A discovery manifest is one JSON file
containing API definitions, supporting evidence and their relationships.

## See how a service points to its definitions

Each service names its API address and refers to the documents stored in `artifacts`. Both examples below use document IDs in those references, so the definitions still match the right service after you move the manifest.

- **REST.** Suppose `https://api.example.com/` serves `GET /items/{item_id}`. Store the OpenAPI file as one document and put its ID in the service's `schemaArtifact` field. Leave `operationArtifacts` empty because the OpenAPI file already describes the GET. [Sample OpenAPI file](../tests/fixtures/openapi.json)
- **GraphQL.** Suppose `https://api.example.com/graphql` serves `GetItem`. Store the schema and the named queries and mutations as separate documents. Put the schema's ID in `schemaArtifact` and the operation document's ID in `operationArtifacts`. [Sample schema](../tests/fixtures/schema.graphql) · [Sample operations](../tests/fixtures/operations.graphql)

Run either offline import example to see how its definitions become a client. [Import examples](discovery-pipeline.md#connect-a-different-producer)

## Version 1 fields

The normative structural schema ships with the package at
[`discovery-manifest-v1.schema.json`](../src/website_client/schemas/discovery-manifest-v1.schema.json).
Consumers also check hashes, references, dependency cycles, byte limits and API
definition validity. Unknown versions and additional fields are rejected.

| Field | Meaning |
| --- | --- |
| `format` | Exactly `website-client-discovery`. |
| `version` | Integer `1`. |
| `stage` | `discovery` or `normalized`. Generation revalidates either stage. |
| `producer` | Producer `name` and `version`; a claim of origin, not authentication. |
| `createdAt` | ISO 8601 timestamp including timezone. |
| `artifacts` | Complete UTF-8 content, kind, identity, hash and provenance. |
| `services` | API endpoint, protocol and explicitly associated artifact IDs. |
| `sourceBundles` | Source manifests, with each input's SHA-256 digest, producer and creation time. |
| `normalization` | Policy version, unassigned contract artifacts and limitations. |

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
GraphQL operation documents belong to a particular
endpoint, not a global pool. The default service ID is `service-` followed by the
first 16 hexadecimal characters of SHA-256 of `protocol + "\0" + endpoint`.
The endpoint is canonical HTTPS, with a lowercase authority and `/` for an empty
path; the default `:443` port, query values, embedded credentials and fragments
are excluded. Captured numeric or identity path segments may be templates. Runtime client commands still
require their actual `--url`.

Confidence is `published`, `external`, `observed`, `declared` or `inferred`.
It does not establish live behavior or successful execution. A mutation may be
fully described yet remain unexecuted. Reports retain form declarations and
blocked request shapes without manufacturing a server schema from them.

## Trace service observations

A service may include an `exchanges` array. Each entry has a unique lowercase SHA-256 `id` and a nonempty `sourceArtifacts` array of distinct HAR artifact IDs. Count the entries to get the number of distinct observations. In Python, use `service.observation_count`. An empty array means zero observations. An absent array means the count is unknown. Reading an older version 1 manifest leaves the array absent.

Discovery hashes the origin, route template, method, operation name, query names, body shapes, status, media type, capture time and request identifier when available. A sanitized HAR entry carries the result as `_exchangeId`. Reimport preserves a well-formed ID on entries marked `_sanitized`. Treat these producer claims as unverified evidence. Capture times with offsets compare in UTC. Without a distinguishing time or request identifier, identical sanitized structures count once. The ID excludes sample values, filenames and entry positions.

Merging unions the HAR references for each exchange within a service. The inventory covers only producers that supplied evidence. The discovery report counts distinct observations separately from stored HAR entries. Repeated request and response shapes retain alternatives without inferring required fields. When peer OpenAPI definitions conflict, merge rejects the choice and names disputed required properties at matching schema locations in JSON or YAML definitions.

Inspect `unresolvedUrls` in `discovery.json` for unverified JavaScript `fetch` references. Each entry gives the script location, character offset and a masked URL pattern. Expressions remain unresolved. The scanner never evaluates JavaScript, follows these URLs or assigns them to a service.

## Normalization and selection

Normalization parses operation documents, resolves their fragments and variables,
and validates operations against a schema when one is assigned. Without a schema,
valid bound operation documents remain generation-ready. Complete schemas enable
stronger validation and generated input/response models. Conflicting operation
definitions block that service. Similar schemas are not evidence that an unbound
document belongs to an endpoint. Use explicit binding flags or have the upstream
producer supply the association.

Services become `ready`, `review_required` or `blocked`, with issues and operation
names. Inferred OpenAPI needs `--allow-inferred` at generation. Published schemas
supersede inferred samples for the same service; superseded evidence is retained.
Generation automatically selects a single ready service and records other
services and unassigned documents in `generation.json`. Multiple ready services require
`--service`. Readiness is structural, not a live compatibility claim.

Merge at most 20 inputs with repeated `normalize --input` arguments. Matching
service IDs must describe the same protocol and endpoint. Missing schemas can be
filled; conflicting published schemas, conflicting inferred schemas or colliding IDs are rejected. Normalized
manifests can be normalized again without accumulating new transformations.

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
