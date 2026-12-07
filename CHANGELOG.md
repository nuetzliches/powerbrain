# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Retrieval switches completely to the multivector mechanism the NEXUS apps use
(nuetzliches/nutsAI#9). This is a breaking change for deployments: the
embedding endpoint must serve `/v1/embeddings/multivector`, and existing
collections are migrated on the first ingestion start.

### Changed

- **Embedding and search are multivector-only** (`shared/multivector.py`): Sauerkraut
  ColBERT token vectors + MUVERA from `POST {EMBEDDING_PROVIDER_URL}/v1/embeddings/multivector`
  (profile `sauerkraut-128-v1`) plus client-side BM25 (fastembed `Qdrant/bm25`, baked into the
  images). Qdrant fetches BM25/MUVERA candidates and ranks them exactly with ColBERT MaxSim;
  `top_k × 5` still reach the OPA filter. `EMBEDDING_PROVIDER_URL` is required (no Ollama fallback).
- `rerank_score` is now the MaxSim score relative to the best hit of the search (0..1);
  `rerank_options` boosts keep working on that scale. `rerank_query` is accepted and ignored.
- Qdrant collections `pb_general`/`pb_code`/`pb_rules` are aliases for `<name>_mv1`, created by
  the ingestion service on startup. Legacy dense collections are re-embedded on startup from their
  (already pseudonymized) payload text with point IDs and payloads kept, a frozen copy
  `<name>_dense1` stays for rollback. Meanwhile writes get `503` (`Retry-After: 60`), search
  reports "being migrated", and ingestion `/health` shows the progress
  (`MULTIVECTOR_MIGRATION_ON_STARTUP`, default `true`).
- Quickstart, seed and E2E fixtures no longer create 768-dim collections or pull
  `nomic-embed-text`; they wait for the ingestion service's collections instead.
- The accuracy-drift job samples only the `muvera` vector and re-seeds its baseline when the
  embedding dimension changes (otherwise the old centroid would report "no signal" forever).
- `evaluation/run_eval.py` evaluates the multivector search.
- New pinned dependency `fastembed==0.9.1` (mcp-server, ingestion).

### Added

- `scripts/reindex_multivector.py` — `build` (pre-build `<name>_mv1` while the previous release
  still serves, so the startup migration only embeds the delta), `migrate`, `status`,
  `rollback --yes`.

### Removed

- The `reranker/` service and image, `shared/rerank_provider.py`, the `local-reranker` compose
  profile, `RERANKER_*` settings, the reranker health indicator (R-04), transparency entry,
  Prometheus job, metrics and alerts (`RerankerDown`, `HighRerankerFallbackRate`,
  `HighRerankerLatency`; `RerankerScoreDrift` is now `RankScoreDrift`), and the dashboard panels.
- The dense embedding path (`EmbeddingProvider`, `EMBEDDING_MODEL`) and the TEI service of the
  `gpu` profile.
- `scripts/seed_demo_search_data.py` and `scripts/smoke_search_first_mvp.py` (wrote dense vectors
  directly into Qdrant and tested the reranker fallback).

## [0.12.3] - 2026-08-18

Unlike 0.12.2 this one does touch the images: the knowledge-graph write path
and four MCP query builders changed.

### Fixed

- **Graph writes were not idempotent, so every sync run duplicated the graph** —
  `create_node` and `create_relationship` in `mcp-server/graph_service.py` built
  plain Cypher `CREATE` statements. `CREATE` checks nothing for uniqueness, so a
  repeated sync never errored and simply inserted another copy of every node and
  edge it had already written. For edges it was worse than linear: the statement
  is `MATCH (a), (b) CREATE (a)-[r]->(b)`, and `MATCH` returns the cross product
  of both sides, so on run N it found N copies per side and created N² edges —
  edge count grows with the sum of k². The same class of bug was fixed once
  before in the `init-db/003` demo seed (0.11.3); this is the remaining occurrence,
  in the primitives themselves, and it affected every caller of the `graph_mutate`
  tool rather than one migration.

  Both functions now `MERGE`. `create_node` merges on the identity property
  (`id`, falling back to `name`) and applies the remaining properties with `SET`,
  so a re-sync with changed data is an update rather than a second node. A node
  with no properties at all keeps `CREATE`, because `MERGE` on a bare label would
  match any existing node of that type. `create_relationship` merges the edge and
  applies edge properties with `SET` rather than putting them inside the merge
  pattern — a property in the pattern would make every changed value create an
  additional edge, which is the duplication being fixed. Node deduplication is
  what removes the cross product: with one node per identity, `MATCH (a), (b)`
  binds exactly one on each side.

  `create_node` now logs its sync action as `upsert` instead of `create`, which
  also makes pre-fix and post-fix rows in `graph_sync_log` distinguishable.

  Note for operators: `MERGE` makes re-syncs stable, but it does not invent an
  identity. Where a caller passes a non-unique value as `id` — a project *name*
  that repeats across customers, say — the merge collapses those onto one node by
  design. That is a data-modelling question for the caller, not something this
  fix can resolve.

- **The static security scan failed on every run and reported green** — `bandit`
  found 12 medium-severity issues and exited 1 each time, but the step is
  `continue-on-error: true`, so the check stayed green and the output only
  existed inside a collapsed log nobody opens. Same failure mode as the
  dependency audit below, on the step that was left out of scope there. All 12
  are now resolved rather than tolerated, so the run is clean and the next
  finding is the only thing in it: four queries that interpolated an
  already-clamped `LIMIT` bind it as a parameter instead (`review_pending`,
  `export_audit_log`, both `list_incidents` branches), which removes two
  findings outright and leaves one rule behind — these queries interpolate
  validated identifiers and literal fragments, never a caller value. The
  remaining ten carry a `# nosec Bxxx` marker with the reason next to it: seven
  `B608` where the dynamic part is a `$n`-placeholder fragment or a
  module-level constant (and, for Apache AGE, a cypher string that cannot be
  parameterised at all, built only by helpers that run every label through
  `_require_identifier()` and every value through `_escape_cypher_value()`), and
  three `B104` where a containerised service binds its own interfaces so it is
  reachable on `pb-net` — what reaches the host is a compose port-publishing
  decision. The step itself gets the same treatment the audit got: it invoked
  bandit twice, once for the JSON artifact and once for console output, so the
  uploaded report and the text people read could disagree; it now runs once and
  renders the summary from that JSON. Findings land in the job summary as a
  table, each one also raising a file annotation on its line, and a scan error
  or an unexplained non-zero exit annotates too — a file bandit cannot parse is
  a hole in coverage that never appears as a finding. The summary reports the
  suppression count on every run, including clean ones, so `# nosec` markers
  cannot quietly accumulate. (#262)

## [0.12.2] - 2026-08-18

This release changes CI and documentation only — the service images are
functionally identical to 0.12.1.

### Security

- **Three `cryptography` advisories assessed and accepted, with an expiry** —
  `cryptography==48.0.1` carries PYSEC-2026-3552, -3553 and -3554. It is
  transitive, so no pin fixes it: `presidio-anonymizer==2.2.364` declares
  `cryptography>=48.0.1,<49.0.0` while the fixes ship in 49.0.0 and 50.0.0, and
  `2.2.364` is the latest release on PyPI — pinning higher yields a resolver
  conflict, not a fix. What the cap does do is scope the blast radius:
  `pb-ingestion` is the only image installing `presidio-anonymizer` and
  therefore the only one resolving `cryptography` to 48.0.1. All three
  advisories are confined to two API surfaces — `pkcs7_decrypt_*` and
  `cryptography.x509.verification` — and neither is reachable here. The three
  packages that pull the library in use it for something else entirely: RS256
  signing of the GitHub App assertion (`pyjwt[crypto]`), AES operators that the
  PII scanner never configures because it pseudonymises by direct replacement
  (`presidio-anonymizer`), and an Entra ID client-secret grant that parses no
  certificate (`msal`). Outbound TLS verification runs through `ssl`/OpenSSL and
  `certifi`, not through this library's verifier; inbound TLS is terminated by
  Caddy, which is Go. Recorded as an accepted risk in the new
  `docs/dependency-audit.md` with a review date of 2026-11-18 and the four
  conditions that reopen it, and suppressed in the audit step via
  `--ignore-vuln` so that a reported finding continues to mean something new
  rather than the same three lines every run. (#258)

### Fixed

- **The dependency audit skipped files and still reported success** — the
  `security-scan` job ran four `pip-audit` invocations as four plain lines in a
  `run:` block. GitHub runs those under `bash -e`, and `pip-audit` exits 1 when
  it finds something, so a finding in the second file ended the step before the
  third and fourth were ever audited. `continue-on-error: true` then swallowed
  the failure and the check went green. Two requirement files were therefore
  unaudited while the job actively signalled that they had been checked — worse
  than having no audit at all, because nobody goes looking. The step now audits
  each file, collects the statuses instead of aborting, and exits with the
  collected result. The file list comes from `git ls-files '*requirements*.txt'`
  rather than being spelled out, which also closes the four files that were
  never in the list (`reranker`, `demo`, `requirements-dev`, the Office 365
  adapter), and means a requirements file added later cannot be left out by
  being forgotten. `--strict` turns a dependency that could not be resolved into
  a reported failure rather than a skipped line inside a passing run.
  `continue-on-error` stays — a CVE published in a transitive dependency should
  not block every unrelated PR — but a finding is no longer indistinguishable
  from a clean run: the per-file result is written to the job summary with the
  audit output inlined, and a workflow annotation points at it. The scanners
  themselves are installed with `--constraint requirements-dev.txt` instead of
  unpinned, since an unpinned `pip install` in CI is the supply-chain hole this
  job exists to find. (#257)

## [0.12.1] - 2026-08-17

### Fixed

- **Outbound calls were indistinguishable in traces** — the httpx
  instrumentation names client spans after the HTTP method alone, so every
  dependency a service talks to collapsed into two spans, `GET` and `POST`. A
  trace showed that a call happened but not who was called, which is the main
  thing an outbound hop is worth recording. `shared/telemetry.py` now registers a
  `request_hook` that renames them to `<METHOD> <host><path>`; there is no
  span-name callback in this instrumentation, so the hook is the supported way.
  Numeric and UUID path segments are generalised to `/{id}`, because span names
  are a dimension for span-to-metric connectors and an id there costs one series
  per record. The async client path needs its own coroutine wrapper: the
  instrumentation validates that hook with `iscoroutinefunction` and silently
  drops a plain function, so passing the sync hook would have renamed sync calls
  while leaving async ones bare — covered by a test.


## [0.12.0] - 2026-08-17

### Security

- **Exact dependency pins** — every `requirements*.txt` now pins exact versions
  (`==`) instead of open `>=` ranges. An open range means each `pip install` —
  in CI, in a Docker build, on a laptop — silently takes whatever is newest on
  PyPI at that moment. On 2026-03-24 the malicious LiteLLM releases `1.82.7`
  and `1.82.8` were live for roughly 40 minutes; the pin at the time was
  `litellm>=1.60`, so any build inside that window would have installed the
  backdoor. No build ran then — the first CI workflow landed on 2026-03-26,
  `pb-proxy` sits behind an opt-in compose profile that the E2E stack does not
  activate, and no local artefacts of those versions exist. Upper bounds at the
  next major would not have helped either: `1.82.8` sits inside `>=1.60,<2.0`.
  Rationale and the remaining gap — transitive dependencies are still unpinned —
  are documented in CLAUDE.md under "Dependency Pinning".
- **Dependabot coverage completed** — added pip entries for `/`
  (`requirements-dev.txt`), `/ingestion/adapters/office365` and `/demo`. With
  exact pins, a directory Dependabot does not watch never receives security
  patches, which is strictly worse than an open range.
- **Reranker image no longer bypasses its pins** — `reranker/Dockerfile`
  installed an unpinned inline package list and ignored
  `reranker/requirements.txt` entirely. It now installs from that file, still
  via the PyTorch CPU index.

### Changed

- **Ported to MCP Python SDK 2.0** — `mcp` moves from `1.29.0` to `2.0.0` and
  both services move with it. `mcp-server/server.py` binds its handlers through
  the `on_list_tools` / `on_call_tool` constructor params instead of the removed
  `@server.list_tools()` / `@server.call_tool()` decorators; the handlers now
  take `(ctx, params)` and return `ListToolsResult` / `CallToolResult`. The tool
  definitions and `TextContent(...)` blocks are untouched — 2.x keeps the
  `inputSchema` field alias and populates by name, so only the two handler
  signatures actually changed. In `pb-proxy/tool_injection.py` the replacement
  `streamable_http_client` drops `headers=` in favour of a caller-supplied HTTP
  client and yields two streams instead of three; both call sites now share one
  `_mcp_session()` helper.
- **httpx2 alongside httpx** — the MCP SDK's HTTP stack from 2.0 on is `httpx2`,
  a separate distribution rather than a new httpx release. `pb-proxy` imports it
  directly to attach auth headers. Passing a plain `httpx` client where the SDK
  expects `httpx2` is *accepted* and then silently stops delivering
  server-initiated messages, so client construction is centralised in
  `_mcp_session()` with that caveat recorded at the call site.
  `shared/telemetry.py` additionally registers `HTTPX2ClientInstrumentor`:
  without it the pb-proxy → mcp-server hop loses its parent span and tool calls
  surface as orphan traces in Tempo. Note for deployers: httpx2 defaults to the
  OS trust store instead of certifi's bundle, so a private CA installed only at
  OS level is honoured by MCP connections and rejected by everything else — both
  clients accept `SSL_CERT_FILE`, which is now the documented lever. See
  "Outbound TLS (Certificate Trust)" in `docs/deployment.md`.

### Fixed

- **CI red since late July** — `mcp[server]>=1.27.1` resolved to `mcp 2.0.0`,
  whose API drops the `Server.list_tools()` decorator used in
  `mcp-server/server.py` and `streamablehttp_client` used in
  `pb-proxy/tool_injection.py`. Test collection failed on both; the cascading
  `DuplicateTimeseries` errors were a symptom of the half-executed imports, not
  an independent fault. `mcp` was first held at `1.29.0`, the last 1.x release,
  to make the suite pass again (1115 passed, 20 skipped, 70.45% coverage). The
  port to the 2.x API has since landed — see "Ported to MCP Python SDK 2.0"
  under Changed above.
- **Reranker tracing was silently disabled** — the image never installed the
  OpenTelemetry packages its `requirements.txt` declares, so
  `shared/telemetry.py` degraded to disabled even though `docker-compose.yml`
  configures the service with `OTEL_ENABLED=true` and an OTLP endpoint.
  Installing from `requirements.txt` now also brings in `pydantic` and the OTel
  packages, so the reranker traces as documented.
- **Dead `[server]` extra** — `mcp[server]` requested an extra that no `mcp`
  release provides (pip: "does not provide the extra 'server'"), so it had
  always installed nothing. Dropped.
- **Doubled tool names for self-namespacing MCP servers** — pb-proxy applied a
  server's configured `prefix` unconditionally, so a server that already
  namespaces its own tools got the prefix twice. A timecockpit-mcp entry
  configured with `prefix: tc` injected `tc_tc_list_timesheets`,
  `tc_tc_create_timesheet`, … because that server publishes its tools as `tc_…`
  already — names that no skill or prompt written against the MCP server
  matches. Prefixing is now idempotent (`_prefixed_tool_name`): a name that
  already starts with `<prefix>_` is left alone, everything else is still
  prefixed, so names stay unique across servers. Dropping the prefix from the
  config would not have fixed it — `McpServerConfig` defaults `prefix` to the
  server name, which yields `timecockpit_tc_list_timesheets` — and an empty
  prefix would leave that server's non-`tc_` tools unnamespaced. No behaviour
  change for the powerbrain server, whose tools are not named `powerbrain_*`.
  PII routing is unaffected: `ToolEntry.needs_pii_scan` matches
  `pii_scanned_tools` against the unprefixed `original_name`.
- **MCP discovery failures logged without their cause** — a server that failed
  tool discovery was logged as `Optional server '…' unreachable: unhandled
  errors in a TaskGroup (1 sub-exception)`. The MCP streamable-http client runs
  its read/write pumps in an anyio task group, so the real failure arrives
  wrapped in an `ExceptionGroup` whose own `str()` carries no HTTP status, auth
  rejection or connection error — and the line repeats once per refresh
  interval with no way to tell why, so the cause could only be found by
  re-running discovery by hand. Discovery failures are now flattened
  (`_describe_exception`) to their leaf exceptions, recursively since groups
  nest, and logged as `Type: message` — e.g. `HTTPStatusError: Client error
  '401 Unauthorized' for url '…'` or `ConnectError: All connection attempts
  failed`. Multi-line leaf messages are collapsed so one failure stays one log
  line, and the full traceback is emitted separately at debug level via
  `exc_info`. Applies to both the required (`log.error`) and optional
  (`log.warning`) branches.
- **Healthchecks for `reranker` and `pb-proxy` could never pass** — both invoked
  `curl`, which neither image contains: `reranker/Dockerfile` and
  `pb-proxy/Dockerfile` build `FROM python:3.12-slim` and never install it, so
  every probe exited with `exec: "curl": executable file not found in $PATH` and
  both containers stayed perpetually unhealthy. Anything gating on
  `depends_on: condition: service_healthy` against them would wait forever.
  Both now use the `python3 -c "import urllib.request; …"` pattern already used
  by `mcp-server` and `ingestion` instead of installing curl, so the images stay
  small. Semantics are unchanged — `urlopen()` raises on any non-2xx exactly
  where `curl -f` failed, and both endpoints answer 200 even while degraded
  (`{"status":"loading"}` on the reranker, `{"status":"degraded"}` on the proxy,
  whose auth middleware whitelists `/health`). Interval, timeout and retries are
  untouched. `docker-compose.ghcr.yml` only overrides `image:`, so the prebuilt
  GHCR images — broken identically, since they come from the same Dockerfiles —
  are covered by the same change. The `ollama` and `vllm` healthchecks keep
  using curl; those are third-party images that ship it.

## [0.11.1] - 2026-05-27

Patch release fixing a silent rate-limiter outage in the MCP server. No
database migrations, no breaking changes.

### Fixed

- **Rate limiter silently disabled** — `RateLimitMiddleware` read the agent
  id from `user.identity`, but the MCP SDK's `AuthenticatedUser` (a Starlette
  `SimpleUser`) never implements `identity` — the inherited property raises
  `NotImplementedError`. The `hasattr(user, "identity")` guard did not help,
  since `hasattr` only swallows `AttributeError`, so the error propagated into
  the fail-open `except` block and every authenticated request bypassed rate
  limiting (logging `Rate limiter error, request is being passed through`)
  despite `RATE_LIMIT_ENABLED=true`. The middleware now reads `username` (the
  OAuth `client_id`), matching the existing `_auth_user` helper. Regression
  tests added in `mcp-server/tests/test_rate_limiter.py`.

### Changed

- **CI / branch flow** — `pr-validate` now runs on PRs to both `development`
  and `master` (was `master`-only), so feature PRs into `development` are
  validated and the `development → master` release merge re-runs the full
  suite. New `master-guard` workflow adds a required `guard-source-branch`
  check that blocks `master` PRs not originating from
  `development`/`release/*`/`hotfix/*`.

## [0.11.0] - 2026-05-27

Adds a dedicated `infinity` reranker backend so deployments backed by an
Infinity server (`michaelf34/infinity`) can use neural reranking out of the
box. Previously the only `/v1/rerank` backend was `tei`, whose `texts[]`
request and bare-array response are incompatible with Infinity's
`documents[]` + `{results: [{index, relevance_score}]}` schema, while the
`cohere` backend matched the schema but targets `/v2/rerank`. Additive and
backward-compatible — the default backend stays `powerbrain`.

### Added

- **`infinity` reranker backend** — New `InfinityRerankProvider` in
  `shared/rerank_provider.py`, selectable via `RERANKER_BACKEND=infinity`.
  Posts the Cohere-style `documents[]` payload to `{RERANKER_URL}/v1/rerank`
  and parses the `{results: [{index, relevance_score}]}` envelope (sorting by
  relevance, truncating to `top_n`); model name is optional. Covered by unit
  tests in `shared/tests/test_rerank_provider.py` and an integration test in
  `mcp-server/tests/test_reranker_integration.py`. Backend docs in
  `docs/architecture.md`, `CLAUDE.md`, and `.env.example` now list all four
  backends and their request schemas.

## [0.10.1] - 2026-05-25

Routine dependency-maintenance release on top of v0.10.0 — no
service-code changes, no DB migrations, no breaking changes. Picks up
the Dependabot backlog accumulated since v0.10.0 and refreshes the
floor of every Python pin we shipped with v0.10.0 to the latest 2026-05
upstream release.

### Dependencies

- **Stack-wide pin floor refresh.** Bumped 21 Python deps across
  `mcp-server/`, `ingestion/`, `pb-proxy/`, `reranker/`, and `worker/`
  requirements to the current upstream releases. All bumps are
  loosen-the-floor (`>=`) changes; CI (unit-tests, opa-tests,
  docker-build, security-scan) green on master after each merge.
  - **`mcp-server`** — `qdrant-client >= 1.18.0`
    ([#156](https://github.com/nuetzliches/powerbrain/pull/156)),
    `uvicorn >= 0.47.0`
    ([#158](https://github.com/nuetzliches/powerbrain/pull/158)),
    `pydantic >= 2.13.4`
    ([#163](https://github.com/nuetzliches/powerbrain/pull/163)),
    `asyncpg >= 0.31.0`
    ([#167](https://github.com/nuetzliches/powerbrain/pull/167)),
    `jsonschema >= 4.26.0`
    ([#169](https://github.com/nuetzliches/powerbrain/pull/169)).
  - **`ingestion`** — `python-docx >= 1.2.0,<2.0`
    ([#157](https://github.com/nuetzliches/powerbrain/pull/157)),
    `spacy >= 3.8.14`
    ([#161](https://github.com/nuetzliches/powerbrain/pull/161)),
    `cachetools >= 7.1.1`
    ([#162](https://github.com/nuetzliches/powerbrain/pull/162)),
    `pyyaml >= 6.0.3`
    ([#165](https://github.com/nuetzliches/powerbrain/pull/165)),
    `fastapi >= 0.136.1`
    ([#170](https://github.com/nuetzliches/powerbrain/pull/170)).
  - **`pb-proxy`** — `litellm >= 1.83.7`
    ([#145](https://github.com/nuetzliches/powerbrain/pull/145)),
    `uvicorn >= 0.47.0`
    ([#160](https://github.com/nuetzliches/powerbrain/pull/160)),
    `asyncpg >= 0.31.0`
    ([#166](https://github.com/nuetzliches/powerbrain/pull/166)),
    `opentelemetry-api >= 1.42.1`
    ([#177](https://github.com/nuetzliches/powerbrain/pull/177)),
    `opentelemetry-instrumentation-httpx >= 0.63b1`
    ([#178](https://github.com/nuetzliches/powerbrain/pull/178)).
  - **`reranker`** — `torch >= 2.12.0`
    ([#168](https://github.com/nuetzliches/powerbrain/pull/168)),
    `uvicorn >= 0.47.0`
    ([#172](https://github.com/nuetzliches/powerbrain/pull/172)),
    `opentelemetry-instrumentation-fastapi >= 0.63b1`
    ([#179](https://github.com/nuetzliches/powerbrain/pull/179)),
    `sentence-transformers >= 5.5.1`
    ([#180](https://github.com/nuetzliches/powerbrain/pull/180)),
    `opentelemetry-sdk >= 1.42.1`
    ([#181](https://github.com/nuetzliches/powerbrain/pull/181)).
  - **`worker`** — `qdrant-client >= 1.18.0,<2.0`
    ([#159](https://github.com/nuetzliches/powerbrain/pull/159)).

## [0.10.0] - 2026-05-13

First minor bump since v0.9.0. Two PRs shipped together: (1) the
chat-path-bypass documentation refresh that names the structural limit
of the Community tier when Anthropic consumer plans (Pro/Max) are in
the picture, and (2) the privacy-incident MCP-tool layer + 72-hour
deadline watcher on top of the long-standing `privacy_incidents`
schema. No DB migrations, no breaking config changes — the OPA
`pb.config.incidents` block is additive and the new MCP tools are
gated by the same `pb_` API-key auth as every other tool.

### Added

- **Privacy Incident MCP Tools (B-47, GDPR Art. 33/34)** — Five MCP tools
  expose the `privacy_incidents` schema that has been carrying detection
  signals since the EU AI Act push: `report_breach` (any authenticated
  role), `list_incidents` / `assess_incident` / `notify_authority` /
  `notify_data_subject` (admin-only). The new OPA package `pb.incidents`
  owns RBAC plus a configurable risk-score (high/medium/low PII weights ×
  subject-count brackets × data-category multiplier × notifiable
  threshold). A new `incident_deadline_check` worker job (every 15 min)
  classifies open incidents into `warning`/`critical`/`overdue` buckets
  and exposes them via three new Prometheus alert rules
  (`IncidentAssessmentOverdue`, `IncidentNotificationDeadlineImminent`,
  `IncidentNotificationOverdue`) so the 72-hour Art. 33 deadline cannot
  silently slip past operations. 19 MCP unit tests + 21 OPA tests.
  Powerbrain records the evidence chain only; the outbound notification
  (email to authority, letter to subject) remains an organisational
  workflow. Spec: [`docs/specs/2026-05-12-incident-mcp-tools.md`](docs/specs/2026-05-12-incident-mcp-tools.md).
- **Edition Boundary Transparency** (PR #153) — Documented that
  Anthropic consumer plans (Claude Pro/Max, both Desktop App and Code
  via `/login`) cannot be redirected to `pb-proxy` because their OAuth
  flow ignores `ANTHROPIC_BASE_URL`. New
  [`docs/compliance-claude-desktop.md`](docs/compliance-claude-desktop.md)
  one-pager with the three-tier mitigation model (real-time proxy /
  detective chat-history ingest / endpoint DLP), DPA vs EU AI Act
  distinction, and scenario recommendations.
  [`docs/editions.md`](docs/editions.md) gained an "Edition boundary"
  section with the three-data-paths matrix (ingest / tool calls / chat
  content). Cross-links from README, `getting-started.md`,
  `gdpr-external-ai-services.md`, `CLAUDE.md`.

## [0.9.3] - 2026-05-09

Routine dependency-maintenance release on top of v0.9.2 — no
service-code changes, no DB migrations, no breaking changes. Picks up
the Dependabot backlog accumulated since v0.9.0 and refreshes the
floor of every Python pin we shipped with v0.9.2 to the latest 2026-05
upstream release.

### Dependencies

- **Stack-wide pin floor refresh.** Bumped 14 Python deps across
  `mcp-server/`, `ingestion/`, `pb-proxy/`, and `reranker/` requirements
  to the current upstream releases. All bumps are loosen-the-floor (`>=`)
  changes; CI (unit-tests, opa-tests, docker-build, security-scan)
  green on master after each merge.
  - **`pb-proxy`** — `fastapi >= 0.136.1`
    ([#151](https://github.com/nuetzliches/powerbrain/pull/151)),
    `pydantic >= 2.13.4`
    ([#150](https://github.com/nuetzliches/powerbrain/pull/150)),
    `prometheus-client >= 0.25.0`
    ([#147](https://github.com/nuetzliches/powerbrain/pull/147)),
    `mcp >= 1.27.1`
    ([#138](https://github.com/nuetzliches/powerbrain/pull/138)).
  - **`mcp-server`** — `starlette >= 1.0.0`
    ([#149](https://github.com/nuetzliches/powerbrain/pull/149)),
    `cachetools >= 7.1.1`
    ([#146](https://github.com/nuetzliches/powerbrain/pull/146)),
    `tenacity >= 9.1.4`
    ([#142](https://github.com/nuetzliches/powerbrain/pull/142)),
    `mcp >= 1.27.1`
    ([#140](https://github.com/nuetzliches/powerbrain/pull/140)),
    `opentelemetry-instrumentation-fastapi >= 0.62b1`
    ([#137](https://github.com/nuetzliches/powerbrain/pull/137)).
  - **`ingestion`** — `pydantic >= 2.13.4`
    ([#148](https://github.com/nuetzliches/powerbrain/pull/148)),
    `opentelemetry-api >= 1.41.1`
    ([#143](https://github.com/nuetzliches/powerbrain/pull/143)),
    `presidio-analyzer >= 2.2.359`
    ([#141](https://github.com/nuetzliches/powerbrain/pull/141)),
    `pyjwt >= 2.12.1`
    ([#139](https://github.com/nuetzliches/powerbrain/pull/139)),
    `beautifulsoup4 >= 4.14.3,<5.0`
    ([#136](https://github.com/nuetzliches/powerbrain/pull/136)).
  - **`reranker`** — `pydantic >= 2.13.4`
    ([#144](https://github.com/nuetzliches/powerbrain/pull/144)).
- **Held back: `litellm` floor bump**
  ([#145](https://github.com/nuetzliches/powerbrain/pull/145), open).
  `litellm >= 1.83.7` introduces a stricter pydantic constraint that
  conflicts with the rest of the proxy's pin set. Will land in a
  follow-up release once upstream relaxes the bound or once we
  re-pin pydantic accordingly. Current floor `litellm >= 1.80`
  remains in effect.

## [0.9.2] - 2026-05-08

A single performance fix on top of v0.9.1 — no service-code semantics
change, no DB migrations, no breaking changes. Halves the LLM-wait
portion of per-document ingestion latency on backends that support
real concurrency (vLLM, TEI, cloud LLM providers).

### Performance

- **Parallel L0+L1 layer generation in ingestion**
  ([ingestion_api.py](ingestion/ingestion_api.py)). The two LLM calls
  for the L0 abstract and L1 overview of a single document are
  independent (same `processed_chunks`, same stateless
  `completion_provider`, same async-safe `httpx.AsyncClient`) but were
  awaited sequentially. Switched to `asyncio.gather` so both calls run
  concurrently. On a 2026-05-08 re-ingest of 3782 commit-docs, layer
  generation dominated wall time at ~10s of ~12s per document; running
  the two completions in parallel cuts that to ~5s, a ~40% speedup on
  long ingestion runs without changing the model or any of the
  graceful-degradation paths. New unit test
  ([test_layer_generation.py](ingestion/tests/test_layer_generation.py))
  asserts the two `completion_provider.generate` calls overlap in time.
  Single-engine backends without batching (e.g. Ollama on a single
  GPU/CPU) will see less benefit because inference serialises at the
  model level — networking and prompt-prep still overlap.

## [0.9.1] - 2026-05-04

A single CI hardening fix on top of v0.9.0 — no service-code changes,
no DB migrations, no breaking changes. Cuts an explicit release so
downstream infra repos can pin to a version tag.

### Fixed

- **Forgejo build pipeline now publishes version tags**
  ([build-images.sh](scripts/build-images.sh) +
  [.forgejo/workflows/build-images.yml](.forgejo/workflows/build-images.yml)).
  The Forgejo Actions build was tagging images only as `:latest` and
  `:sha-<short>`, never as `:<version>` — so consumers downstream
  (e.g. infra repos pinning the image tag) could not reference a
  release like `0.9.0`. Two changes:
  1. Workflow now triggers on `tags: ['v*']` in addition to `master`,
     and drops the `paths:` filter (release commits are typically
     CHANGELOG-only and would otherwise be skipped). The script's
     own change detection still keeps non-release runs cheap.
  2. `scripts/build-images.sh` reads the new `RELEASE_TAG` env
     (passed by the workflow as `github.ref_name` on tag pushes,
     with a `git describe --exact-match` fallback for local runs)
     and adds a `:${VERSION}` build/push tag alongside the existing
     two. Release-tagged runs also force `rebuild_all=true` so the
     full image set always carries the version tag, even when only
     CHANGELOG.md changed in the release commit.

## [0.9.0] - 2026-05-04

Closes the audit-review backlog filed against v0.8.0
(#101–#105) plus a follow-up security hardening for ingestion auth
(#126).

### ⚠ BREAKING CHANGES

- **Ingestion auth fail-closed**
  ([#126](https://github.com/nuetzliches/powerbrain/issues/126)).
  `INGESTION_AUTH_TOKEN` no longer falls back to allow-all when empty.
  With the default `AUTH_REQUIRED=true`, **mcp-server, pb-proxy,
  ingestion, and pb-worker now refuse to start** if the token is
  missing — surfacing the silent-degradation mode introduced in
  v0.8.0 (B-50, [PR #89](https://github.com/nuetzliches/powerbrain/pull/89))
  as a hard boot failure instead. Mirrors the OPA hardening from
  v0.7.1 ([PR #62](https://github.com/nuetzliches/powerbrain/pull/62))
  and the same `SKIP_*_STARTUP_CHECK` opt-out pattern.

  **Migration:** existing deployments that already provisioned
  `secrets/ingestion_auth_token.txt` (or set the env var) need no
  changes. Deployments mid-rollout with an empty token must either
  set the token, or explicitly set `AUTH_REQUIRED=false` (test/dev
  only — disables ALL auth layers, not only ingestion). Unit-test
  rigs can set `SKIP_INGESTION_AUTH_STARTUP_CHECK=true`; the standard
  `conftest.py` fixtures already do.

- **`pb_audit_force_reset()` signature gains an optional `p_purpose`
  argument and behavior changes**
  ([#101](https://github.com/nuetzliches/powerbrain/issues/101)).
  The function now writes a self-record into `agent_access_log`
  before the truncate so the reset action is captured in the
  cryptographic chain that's about to be archived. As a result,
  `archived_rows` includes the self-record (typically `+1` over the
  previous behavior), and `archived_hash` /
  `audit_archive.last_verified_hash` point to the self-record's
  `entry_hash` (the correct cryptographic snapshot of the archived
  chain) instead of the pre-call tail. Existing zero-arg and
  one-arg callers continue to work via the new default
  `p_purpose=NULL`. Test/staging tooling that asserted on
  `archived_rows` / `archived_hash` literals must update; the
  bundled live tests show the pattern.

### Added

- **`audit_archive.reset_caller` + `reset_purpose` columns**
  ([#101](https://github.com/nuetzliches/powerbrain/issues/101),
  migration `026_audit_force_reset_provenance.sql`). Captures the DB
  role that issued `pb_audit_force_reset()` and the operator-supplied
  reason. Survives in continuity mode; lost in genesis (audit_archive
  is truncated by design, but Postgres statement logs still record the
  function call).
- **`pb_ingestion_auth_enabled{service=...}` Prometheus gauge**
  ([#126](https://github.com/nuetzliches/powerbrain/issues/126)).
  Reports the boot-time decision per service (`1`=token configured,
  `0`=disabled or skipped) so dashboards can alert on degraded mode
  regardless of how the service started.
- **Live PG coverage for the audit_integrity_status worker writes**
  ([#105](https://github.com/nuetzliches/powerbrain/issues/105)).
  New `TestAuditIntegrityStatusLive` class in
  `mcp-server/tests/test_audit_integrity.py` (`PG_INTEGRATION=1`
  gated). Catches future regressions if the worker role loses the
  BYPASSRLS that today makes the UPSERT through `FORCE ROW LEVEL
  SECURITY` work.

### Fixed

- **Audit-worker logs verify result before the cache UPSERT**
  ([#102](https://github.com/nuetzliches/powerbrain/issues/102)).
  When migration 024 hadn't been applied yet (mid-rollback or partial
  setup), the verify result was silently lost: the primary
  `pb_verify_audit_chain_tail()` call succeeded, but the UPSERT into
  the missing `audit_integrity_status` table raised, and the
  exception handler tried the same UPSERT and also failed. Operators
  now see `audit chain verified: {…}` at INFO level (or
  `audit chain invalid: {…}` at ERROR) before the persistence attempt.
- **Transparency snapshot returns `total_checked: null` when the
  cache is stale** ([#104](https://github.com/nuetzliches/powerbrain/issues/104)).
  Previously returned `0`, which the Annex IV renderer dutifully
  formatted as `verified at last check: '0'` — misleading because no
  check had run at all. The snapshot's `stale` flag is the primary
  signal; `total_checked: null` is the JSON-idiomatic
  "value unknown" so consumers can't accidentally read it as zero.
  The compliance-doc renderer now displays `unknown` instead of
  `None`/`0`.
- **Test state pollution in `TestHashChainLive`**
  ([PR #131](https://github.com/nuetzliches/powerbrain/pull/131)).
  The `live_pool` fixture cleaned `agent_access_log` and
  `audit_archive` between tests but not `audit_tail`, so a later
  test's inserts chained from a stale tail and `pb_verify_audit_chain`
  walked them as broken. Fixture now resets `audit_tail` to genesis
  in both setup and teardown, mirroring `TestForceReset.live_pool`.
  Latent bug; only visible under `PG_INTEGRATION=1`.

### Documentation

- **BYPASSRLS dependency on audit-chain writes**
  ([#103](https://github.com/nuetzliches/powerbrain/issues/103)).
  Inline comments in migrations 022 (`audit_tail`) and 024
  (`audit_integrity_status`) explaining that writes succeed only via
  BYPASSRLS — `pb_admin` is `SUPERUSER` by default in the
  `pb-postgres` image. Deployments running the worker as a
  non-superuser role need an explicit INSERT/UPDATE policy or the
  `audit_integrity_status_refresh` job will silently fail and the
  transparency snapshot will degrade to stale.
- **`pb_audit_force_reset()` self-record + `p_purpose`**
  in `docs/audit-chain-migration.md`. Documents the new optional
  `p_purpose` argument and the implications of the in-chain
  self-record on the function's return values.

## [0.8.0] - 2026-04-30

Audit-chain hardening on top of the 0.7.x summarization-pool +
ingestion-auth groundwork. Five issues filed during a recovery
walkthrough after the 0.7.1 concurrency fix get resolved here, plus
a new operator helper for non-production audit resets.

### Added

- **`pb_audit_force_reset()` operator helper**
  ([#97](https://github.com/nuetzliches/powerbrain/issues/97),
  [#99](https://github.com/nuetzliches/powerbrain/pull/99)).
  Single-call replacement for the multi-statement Continuity / Genesis
  recovery procedure documented in
  `docs/audit-chain-migration.md`. Both modes acquire the
  `audit_tail` row lock (cannot race with concurrent inserts) and
  archive the current tail with `chain_valid=false` for forensic
  continuity. `continuity` preserves `audit_archive` and seeds the
  new chain from the archived hash so the verifier walks straight
  through; `genesis` additionally truncates the archive and resets
  `audit_tail.last_entry_hash` to 32 zero bytes. `SECURITY DEFINER`
  with `REVOKE EXECUTE … FROM PUBLIC` — only the DB owner / superuser
  can call it. Test/staging only — no production-environment guard
  yet (see #97 follow-up).
- **Worker-cached `audit_integrity_status`**
  ([#95](https://github.com/nuetzliches/powerbrain/issues/95),
  [#98](https://github.com/nuetzliches/powerbrain/pull/98)).
  New single-row table holding the most recent
  `pb_verify_audit_chain_tail()` result, refreshed by a new pb-worker
  job (`audit_integrity_status_refresh`, every 60 s by default,
  configurable via `AUDIT_INTEGRITY_INTERVAL_SECONDS` and
  `AUDIT_INTEGRITY_TAIL_ROWS`). The transparency report's
  `audit_integrity` field now reads from this cache so the snapshot
  reflects committed state, decoupled from the request-path INSERT
  (consumers see a `checked_at` timestamp and can judge staleness
  themselves). For a live answer, call the `verify_audit_integrity`
  MCP tool.
- **Decoupled summarization LLM pool** ([plan](docs/plans/2026-04-20-separate-summary-llm-pool.md)).
  MCP server now accepts `SUMMARIZATION_PROVIDER_URL` /
  `SUMMARIZATION_MODEL` / `SUMMARIZATION_API_KEY` so the in-pipeline
  summary call can run against its own endpoint instead of competing
  with the pb-proxy agent loop on a shared Ollama slot. Defaults to
  the existing `LLM_*` values — single-endpoint deployments need no
  change. Optional sidecar `pb-ollama-summary` ships under
  `docker compose --profile summary-llm`, exposing port 11435 on the
  host and an internal `http://ollama-summary:11434` endpoint suitable
  for a smaller distilled model (e.g. `qwen2.5:1.5b`).
  `GET /transparency` reports whether the pool is split via
  `models.llm.pool_split`. Closes the follow-up tracked in 0.7.0
  release notes.
- **Service-token authentication for the ingestion API**
  ([B-50](docs/BACKLOG.md)). The ingestion service exposed `/extract`,
  `/pseudonymize`, `/scan`, `/ingest`, `/ingest/chunks`,
  `/snapshots/create`, `/sync`, `/sync/{repo}`, and `/preview` with no
  application-level auth — only Docker-network isolation. A new
  pure-ASGI `IngestionAuthMiddleware` now validates an
  `Authorization: Bearer <token>` header on every request, with
  `/health` and `/metrics*` exempt. The token lives in the new
  `secrets/ingestion_auth_token.txt` Docker Secret (mirrored at
  `/run/secrets/ingestion_auth_token` and read via
  `shared.config.read_secret`). All callers — mcp-server, pb-proxy,
  pb-worker, pb-demo, pb-seed, and the ingestion service's own
  `/sync` loopback into `_ingest_documents` — pass the token. Token
  comparison uses `hmac.compare_digest` for constant-time evaluation.
  Backward-compatible: when the token is empty (e.g. existing
  deployments mid-upgrade), the middleware logs a loud warning at
  startup and lets requests through, so rolling out the secret is not
  a breaking change. `scripts/quickstart.sh` auto-generates a 32-byte
  hex token alongside the existing secrets.
- **`pb_ingestion_auth_failures_total{reason}`** Prometheus counter
  on the new middleware. Labels `missing` (no/invalid header) and
  `invalid` (wrong token) so operators can distinguish "service down"
  from "stale token" without log grepping.
- **E2E test for chat-path document attachments** ([B-51](docs/BACKLOG.md)).
  New suite at `tests/integration/e2e/test_document_attachment.py`
  covers both block shapes (OpenAI `file` via `/v1/chat/completions`
  and Anthropic `document` via `/v1/messages`) plus the three policy
  error paths (413 oversize, 415 disallowed MIME, 403 viewer denied).
  The "PII pseudonymised before LLM" promise is asserted via
  Prometheus counters
  (`pbproxy_documents_extracted_total{status="ok"}` and
  `pbproxy_pii_entities_pseudonymized_total{entity_type="PERSON"}`),
  which keeps the test robust to LLM-provider availability while still
  proving the pipeline ran in order. Pre-generated fixtures live in
  `testdata/documents/` with a regeneration script for when the corpus
  needs to change.
- **Grafana dashboard panels for document extraction**
  ([B-53](docs/BACKLOG.md)). Four new panels appended to the
  *Powerbrain Overview* dashboard under a *Document Extraction* row:
  proxy doc-extract requests/s by MIME + status
  (`pbproxy_documents_extracted_total`), ingestion `/extract` duration
  p50/p95/p99 (`pb_extract_duration_seconds_bucket`), input-size
  heatmap (`pb_extract_bytes_in_bucket`), and ingestion-side success
  vs. error rate (`pb_extract_requests_total`). All metrics were
  already scraped — this just makes them visible.
- **ADR T-6 — markitdown vs. Docling** ([B-52](docs/BACKLOG.md)).
  Decision recorded in `docs/technology-decisions.md`: stay with
  markitdown by default; ship Docling as an opt-in second backend
  when triggers fire (>20% scanned-PDF corpora, repeat extraction
  errors on tabular PDFs/XLSX, or a layout-fidelity-driven adapter).
  Companion benchmark harness `scripts/benchmark_extractors.py` runs
  both extractors on a directory and prints chars-out + latency for
  each — staying outside the production codepath until the
  benchmark data justifies a backend switch.

### Fixed

- **`pb_verify_audit_chain()` detects inconsistent seeds on an empty
  log** ([#94](https://github.com/nuetzliches/powerbrain/issues/94),
  [#98](https://github.com/nuetzliches/powerbrain/pull/98)).
  Previously returned `valid=true, total_checked=0` even when
  `audit_tail.last_entry_hash` disagreed with the resolved archive
  seed — a state that's a guaranteed chain break on the next insert
  (e.g. genesis reset that forgot to truncate `audit_archive`).
  Migration 023 cross-checks the tail in the empty-range path and now
  returns `valid=false, first_invalid_id=1` proactively. Range-scoped
  calls (`p_start_id > 1`) keep their existing behaviour.
- **`export_audit_log` accepts ISO-8601 datetime strings**
  ([#96](https://github.com/nuetzliches/powerbrain/issues/96),
  [#98](https://github.com/nuetzliches/powerbrain/pull/98)). The
  `since` / `until` parameters were passed to asyncpg as raw strings,
  which fails the TIMESTAMPTZ type check with a confusing 500. New
  `_parse_iso_datetime` helper accepts the `Z` / `+00:00` / naive
  variants, returns a structured 422-style error for malformed input,
  and binds real `datetime` instances. Pattern lifted from the
  existing `validate_pii_access_token()` helper.
- **Audit-chain recovery doc accuracy**
  ([#93](https://github.com/nuetzliches/powerbrain/issues/93),
  [#98](https://github.com/nuetzliches/powerbrain/pull/98)).
  `docs/audit-chain-migration.md` no longer claims
  `pb_audit_checkpoint_and_prune` deletes broken segments (the DELETE
  is fail-closed behind `IF v_verify.valid`); Option B's manual
  TRUNCATE uses a CTE pattern that feeds the archive hash into the
  `UPDATE audit_tail` (the previous SQL referenced a non-existent
  column); the genesis-reset path is documented explicitly with the
  caveat that `audit_archive` must be truncated alongside or the
  next insert breaks at id=1.

## [0.7.1] - 2026-04-22

Three concurrency and misconfiguration bug fixes filed against the
0.7.0 production deployment. Each shipped as an independent PR so it
can be reviewed and reverted separately.

### Fixed

- **`POST /sync` works inside the container again** ([#60](https://github.com/nuetzliches/powerbrain/issues/60),
  [#61](https://github.com/nuetzliches/powerbrain/pull/61)).
  The ingestion Dockerfile flattened `ingestion/*` into `/app/`, so
  `ingestion_api.py`'s deferred `from ingestion.sync_service import …`
  (and ~40 more absolute imports across `sync_service.py` and the
  adapters) could never resolve. Preserved the package layout
  (`COPY ingestion/ /app/ingestion/`), added the missing top-level
  `__init__.py`, set `PYTHONPATH=/app/ingestion:/app` so sibling
  imports (`from pii_scanner import …`) keep working without rewriting
  40+ statements, and switched uvicorn to `ingestion.ingestion_api:app`.
  Side effect: the pre-existing compose mount
  `./ingestion/repos.yaml:/app/ingestion/repos.yaml:ro` now targets a
  real path inside the image.

- **Missing OPA policies surface loudly instead of silently denying**
  ([#59 part 2](https://github.com/nuetzliches/powerbrain/issues/59),
  [#62](https://github.com/nuetzliches/powerbrain/pull/62)).
  Every OPA helper used `resp.json().get("result", {})`, which
  collapsed an OPA response with no `result` field (policy not
  loaded) into `allowed=False, min_score=0.0`. That produced the
  mathematically-impossible rejection log
  `quality_score 0.629 < required 0.000` and hours of debugging on
  fresh deployments.
  - New `shared/opa_client.py` with `opa_query()` that raises
    `OpaPolicyMissingError` when `result` is absent.
  - `verify_required_policies()` runs on service startup —
    ingestion, mcp-server, and pb-proxy refuse to boot if a required
    policy package is missing. Env var `SKIP_OPA_STARTUP_CHECK=true`
    opts out for unit tests.
  - Quality gate now uses `min_score=-1.0` as a sentinel when the
    policy is missing, so the value itself flags a configuration
    issue in logs and the `ingestion_rejections` table.
  - 13 new unit tests for the shared helper, 8 regression tests for
    the ingestion missing-policy path.

- **Audit hash chain stays valid under concurrent writers**
  ([#59 part 1](https://github.com/nuetzliches/powerbrain/issues/59),
  [#63](https://github.com/nuetzliches/powerbrain/pull/63)).
  `audit_integrity.valid` flipped to `false` after ingesting 4 861
  documents with concurrency=8, breaking EU AI Act Art. 12
  tamper-evidence. Two separate root causes:
  1. `pg_advisory_xact_lock` serialized trigger execution but did
     not invalidate the parent INSERT's READ COMMITTED snapshot —
     the waiter's SELECT still read the stale tail hash after the
     lock was released.
  2. `BIGSERIAL` assigned `id` via the column DEFAULT *before* the
     trigger ran, so id order and chain order could diverge under
     concurrency. `pb_verify_audit_chain()` walks by `id ASC` and
     flagged any divergence as a break, even when every individual
     hash was sound.
  - New migration `init-db/022_audit_tail_pointer.sql` introduces a
    single-row `audit_tail` table protected by
    `SELECT … FOR UPDATE`, and derives `NEW.id` from
    `last_entry_id + 1` atomically inside the lock. id order now
    matches chain order by construction.
  - `pb_audit_checkpoint_and_prune()` rewritten to take the same
    tail lock instead of the advisory lock.
  - New integration test: 16 writers × 100 rows = 1 600 concurrent
    inserts → chain `valid=true`.
  - `docs/audit-chain-migration.md` documents the operator
    procedure for deployments whose chain is already broken.

## [0.7.0] - 2026-04-20

One optional precision layer for the PII pipeline, plus the Tab-D
demo reliability fixes that came out of a live debugging session on
CPU Ollama.

### Added

- **Semantic PII Verifier (Option B)** (#56): optional precision layer
  that sits between Presidio's `scan_text` output and the rest of the
  ingestion pipeline. Presidio has excellent recall but over-flags
  German compound nouns (`Zahlungsstatus`, `Geschäftsführer`,
  `Sparkasse Köln`) as PERSON / LOCATION. The verifier catches those
  false positives without touching recall.
  - New abstraction `shared/pii_verify_provider.py` (same factory
    pattern as `rerank_provider.py`). Two backends ship: `noop`
    (community default, pass-through) and `llm` (OpenAI-compatible
    chat, e.g. Ollama / qwen2.5:3b).
  - Pattern types (IBAN, email, phone, DOB) skip the verifier — their
    Presidio score is already trustworthy. Ambiguous types batch into
    a single low-temperature chat call per document with ±60-char
    context windows.
  - **Fail-open** on any error: unreachable LLM, malformed JSON,
    timeout → keep every candidate Presidio generated.
  - OPA-policy-driven backend via
    `pb.config.ingestion.pii_verifier.{enabled,backend,min_confidence_keep}`
    so admins flip runtime behaviour through `manage_policies` without
    restarting ingestion.
  - Prometheus metrics:
    `pb_ingestion_pii_verifier_calls_total{entity_type,backend,result}`
    and `pb_ingestion_pii_verifier_duration_seconds{backend}`.
  - Applied in both the production `ingest_text_chunks` per-chunk
    loop and the `/preview` dry-run, so demo Tab E renders
    `{input, forwarded, reviewed, kept, reverted}` stats live plus a
    `verifier.before` snapshot for contrast.
  - Live verification on the NovaTech SharePoint fixture: 9 raw
    Presidio candidates → 6 after verifier (3 false positives removed)
    in ~12 s on qwen2.5:3b CPU.
  - Docs: `docs/pii-verifier.md` (architecture + configuration) and
    `docs/pii-custom-model.md` (long-horizon roadmap for a fine-tuned
    German PII model — triggers, phases, why we're not building it
    today).
- **Tab-D "Advanced proxy settings" expander** (#57): model, request
  timeout (30–600 s), and `max_tokens` (100–1000) editable per run in
  the sales-demo "MCP vs Proxy" tab. Session-scoped; persistent
  override via `PROXY_MODEL` / `PROXY_TIMEOUT` env on the `pb-demo`
  service. Plus a diagnostic panel that surfaces tool-call count,
  finish_reason, and the typical failure modes ("LLM made no tool
  calls" / "Empty response after N LLM call(s) and M tool call(s)").
- **Demo playbook — Tuning section** (#57): new chapter in
  `docs/playbook-sales-demo.md` covering local-LLM levers (timeout,
  `max_tokens`, Ollama warm-up, `OLLAMA_NUM_CTX`, GPU profile, host
  Ollama, hosted fallback model) with effect estimates.
- **Follow-up plan for separated LLM pools** (#57):
  `docs/plans/2026-04-20-separate-summary-llm-pool.md` specifies the
  clean fix for agent-loop vs summary-LLM contention — a second
  `CompletionProvider` instance in `mcp-server` routed through
  `SUMMARIZATION_PROVIDER_URL` / `SUMMARIZATION_MODEL` /
  `SUMMARIZATION_API_KEY`. Tracked for the next release.

### Changed

- **`CompletionProvider.generate()` accepts per-call `timeout`**
  (#57): shared LLM provider abstraction lets callers override the
  httpx client default when they sit behind a stricter upstream
  deadline (e.g. the summary LLM call behind the proxy's
  `TOOL_CALL_TIMEOUT`). Backward-compatible; existing callers unchanged.
- **MCP server `SUMMARIZATION_TIMEOUT`** (#57): new env var (default
  **15 s**) gates the summary LLM call in `search_knowledge` and
  `get_code_context`. Keeps the graceful-fallback branch ("return raw
  chunks") well below the proxy's `TOOL_CALL_TIMEOUT` so the fallback
  response actually reaches the upstream caller.
- **pb-proxy `TOOL_CALL_TIMEOUT`** (#57): default **30 s → 60 s**.
  Required headroom for the mcp-server's summary attempt +
  raw-chunks fallback + response envelope on CPU Ollama. Lower it
  again when pointing at a hosted provider with sub-second latency.
- **Proxy tool allowlist ships by default** (#57):
  `pb-proxy/mcp_servers.yaml` now declares a `tool_whitelist` with
  five entries (`search_knowledge`, `get_document`, `graph_query`,
  `query_data`, `check_policy`). The MCP server still exposes all 23
  tools — they are just hidden from the LLM by default so small
  local models (qwen2.5:3b) stop suffering choice-paralysis from the
  ~8–10 kB of schema overhead. Enterprise deployments with capable
  models (Haiku, gpt-4o-mini, qwen2.5:14b+) can drop the whitelist.

### Fixed

- **Tab D proxy timeout / empty-response deadlock** (#57): the
  pb-proxy agent loop and the mcp-server's forced summarisation
  (`pb.summarization.summarize_required` for `confidential` hits)
  both hit 30 s httpx deadlines simultaneously, so the graceful
  raw-chunks fallback never reached the proxy. Stale symptom in the
  demo: "Read timed out" or "(empty response)" after ~60 s. The new
  `SUMMARIZATION_TIMEOUT=15` + `TOOL_CALL_TIMEOUT=60` ordering makes
  the fallback land ~45 s before the proxy gives up.
- **Demo client default read timeout** (#57): `_ProxyClient.timeout`
  default **60 s → 180 s** (+ `PROXY_TIMEOUT` env override) so a
  slow-but-successful agent-loop iteration on CPU doesn't get killed
  by the HTTP client in Streamlit before the proxy returns.

### Migration notes

- **`SUMMARIZATION_TIMEOUT`** (new env, default 15 s) and
  **`TOOL_CALL_TIMEOUT`** (default raised from 30 s to 60 s) are
  plumbed through `docker-compose.yml`. No action needed unless you
  override these in a custom compose file — in that case, make sure
  `TOOL_CALL_TIMEOUT > SUMMARIZATION_TIMEOUT` by a comfortable margin.
- **`pb-proxy/mcp_servers.yaml` tool_whitelist**: existing deployments
  that rely on tools outside the five-entry default (e.g. LLM-driven
  `submit_feedback` or `graph_mutate`) must explicitly add them to
  the whitelist or remove the whitelist entirely. The MCP server
  still exposes every tool — only the proxy-side injection is
  narrowed.
- **OPA `pb.config.ingestion.pii_verifier` section** (new): defaults
  to `enabled=false`, `backend=noop`. No behaviour change unless you
  opt in. Flip at runtime via `manage_policies` once an LLM endpoint
  is reachable.

### Stats

- **2 merged PRs** since v0.6.0: #56, #57.
- **+1964 / −21** lines across 19 files (2 new source files, 5 new
  docs/plans files).
- Unit tests: full suite **953 passing** (plus 30 intentionally
  skipped, 8 integration-deselected). New `shared/tests/
  test_pii_verify_provider.py` adds comprehensive coverage for the
  verifier's noop/LLM backends, the skip-by-type logic, and the
  fail-open guarantees.
- OPA tests: unchanged pass count (no new Rego paths, only a new
  `pb.config.ingestion.pii_verifier` data section).

## [0.6.0] - 2026-04-19

Four features that together answer the questions enterprise
decision-makers ask most often — *who can see what*, *what happens
to our PII*, and *what does your pipeline do with our documents* —
plus the sales-demo surfaces that make those answers visible in
fifteen minutes.

### Added

- **Sales-Demo UI** (#50): opt-in Streamlit app `pb-demo` on port 8095,
  profile `demo`. Starts out with three tabs:
  - Tab A *Same question, different answers* — analyst vs viewer
    side-by-side on the same query, shows OPA access matrix in action.
  - Tab B *We never stored the secret* — live PII vault scan → ingest →
    HMAC-token reveal with purpose-bound `fields_to_redact`.
  - Tab C *The org behind the answer* — `streamlit-agraph` rendering of
    the NovaTech knowledge graph (8 employees → 3 departments → 4
    projects) via `graph_query`.
  - Plus pre-seeded demo keys (`pb_demo_analyst_localonly`,
    `pb_demo_viewer_localonly`), 6 German-PII customer records, and an
    8-employee graph seed. Quickstart gained `--seed` / `--demo` flags
    and auto-generates Postgres / HMAC / proxy secrets.
  - 15-min presenter script in `docs/playbook-sales-demo.md`.
- **Editions (Community vs Enterprise) + `/vault/resolve`** (#52):
  - Every service advertises `"edition": "community"` (`mcp-server`)
    or `"enterprise"` (`pb-proxy`) on `/health` + `/transparency`.
  - New mcp-server endpoint `POST /vault/resolve` does text-level
    de-pseudonymisation (regex extract `[ENTITY_TYPE:hash]` → SQL
    hash-match → OPA vault policy → purpose-based field redaction →
    audit log).
  - pb-proxy's agent loop calls `/vault/resolve` on tool results under
    the OPA-gated `pb.proxy.pii_resolve_tool_results` policy (enabled /
    allowed_roles / allowed_purposes / default_purpose). Client
    declares purpose via `X-Purpose` header.
  - Stats surface on `_proxy.vault_resolutions` + `X-Proxy-Vault-*`
    response headers.
  - Demo Tab D *MCP vs Proxy* renders both paths side-by-side on the
    same query; purpose toggle changes what gets redacted.
  - Full capability matrix + topology in `docs/editions.md`.
- **Pipeline Inspector + `/preview` endpoint** (#54):
  - New `POST /preview` on the ingestion service: runs the full
    pipeline (optional extract → PII scan → quality score + OPA
    ingestion gate → OPA privacy decision) against a document
    without persisting to PostgreSQL or Qdrant. Returns a structured
    `{extract, scan, quality, privacy, summary}` payload with
    per-phase timings and an explicit `would_ingest` verdict.
  - Demo Tab E *Pipeline Inspector* with three adapter-representative
    fixtures (SharePoint contract, Outlook support email, GitHub
    README) plus optional file upload. Editable `classification` /
    `source_type` / `legal_basis` so the OPA policy effect is
    visible live.

### Changed

- **OPA policy data path** (#50): `opa-policies/data.json` moved from
  the `pb/` subdirectory to the repo-level `opa-policies/` so the OPA
  `run` loader mounts it at `data.pb.config.*` instead of the
  doubly-prefixed `data.pb.pb.config.*`. Without this, the ingestion
  `pii_action` check was silently stuck on the default `block`. CI
  invocations and Docker volume mounts updated; no deployer action
  needed beyond pulling the new image.
- **Graph PII masking** (#51): `_mask_graph_pii` in the MCP server is
  now deterministic and policy-driven. The previous Presidio-per-value
  scan produced inconsistent results on non-English names (Elena →
  `<PERSON>`, Tim → unchanged, Sarah → `<LOCATION>`). New `pb.config.
  graph_pii_keys` section in `data.json` maps graph property keys to
  Presidio entity-type labels; the walker replaces matched values
  with `<ENTITY_TYPE>` deterministically. Admin-editable at runtime
  via `manage_policies`.
- **Access matrix** (#50): `confidential` now includes `analyst` and
  `developer` in addition to `admin`. Matches realistic RBAC for
  customer records and salary bands; `restricted` stays admin-only.
- **Quickstart flags** (#50): `./scripts/quickstart.sh --seed` seeds
  the 21 base documents; `--demo` adds the PII customer records, the
  graph seed, the demo UI profile, the pb-proxy profile, and pulls the
  summarisation model. Auto-generates Postgres / vault / proxy-service
  tokens — no more manual `.env` editing.

### Fixed

- **PII pseudonymisation overlap** (#53): Presidio can emit overlapping
  hits on the same character range (classic case: the trailing digit
  run of a German IBAN is also a valid phone number). The pseudonymiser
  replaced both in descending-position order and produced nested
  artefacts like `[IBAN_CODE:73c1acb4]db0d4]`. New
  `_resolve_overlapping_spans` helper picks one hit per overlap —
  higher score wins, then longer span, then earlier start — and is
  applied consistently in `scan_text`, `mask_text`, and
  `pseudonymize_text`.
- **Graph `find_path`** (#50): `_parse_return_columns` in
  `graph_service.py` was splitting `"RETURN a, r, b LIMIT 1"` into
  three columns and sanitising the third to `"bLIMIT1"`, which broke
  the row lookup. The parser now strips `LIMIT`/`ORDER BY`/`SKIP`/
  `OFFSET` before splitting.
- **DE date-of-birth recognizer** (#50): dropped the pure-numeric
  `dd.mm.yyyy` pattern because it fired on harmless policy dates (e.g.
  "gültig ab 01.01.2025"), which the ingestion quality gate then
  blocked wholesale. The keyword-anchored variant (`Geburtsdatum:`,
  `geb.`, `geboren am`) remains and covers the real use case.
- **Vault schema width** (#50): `pii_vault.pseudonym_mapping.pseudonym`
  was `VARCHAR(20)` — too narrow for longer entity tags like
  `[DE_DATE_OF_BIRTH:…]` or `[EMAIL_ADDRESS:…]`. Migration `021`
  widens it to `VARCHAR(64)` idempotently.
- **pb-proxy bootstrap** (#52): the proxy service token in
  `secrets/mcp_auth_token.txt` must be a registered `api_keys` row so
  the proxy can reach mcp-server under `AUTH_REQUIRED=true`. The
  quickstart now registers it automatically via
  `scripts/register-proxy-key.sh`; previously this was a silent
  startup failure on fresh installs.
- **Seed authentication** (#50): `testdata/seed.py` now sends
  `Authorization: Bearer` on every MCP call; the graph seed step
  previously couldn't initialise the MCP session under the default
  `AUTH_REQUIRED=true`, and the seed container aborted before the
  graph ran.
- **Suggestion buttons in demo Tab A** (#51): moved outside the
  `st.form` so clicks actually fire and update the query / trigger
  the search.

### Migration notes

- **`init-db/020_viewer_role.sql`** (new): widens the `api_keys.
  agent_role` CHECK to include `viewer` so the pre-seeded demo viewer
  key is valid. Existing deployments pick this up on next restart;
  no manual steps required.
- **`init-db/021_widen_vault_pseudonym.sql`** (new): widens
  `pii_vault.pseudonym_mapping.pseudonym` to `VARCHAR(64)`.
  Idempotent — re-runs on existing databases.
- **`opa-policies/data.json`** moved from `opa-policies/pb/data.json`
  (same for `policy_data_schema.json`). Deployers who mount these
  paths directly in custom `docker-compose` overrides should update
  their mounts.
- **pb-proxy service token**: `secrets/mcp_auth_token.txt` is now
  auto-registered by `quickstart.sh`. Manual deployments should run
  `./scripts/register-proxy-key.sh` once after the Postgres init
  completes.

### Stats

- **989 unit tests** pass (13 new), **68.95% coverage** (CI threshold
  68%).
- **131/131 OPA policy tests** pass (12 new for `graph_pii_keys` +
  `pii_resolve_tool_results` + viewer role regressions).
- **5 merged PRs** since v0.5.0: #50, #51, #52, #53, #54.

## [0.5.0] - 2026-04-17

### Added

- **Office 365 Adapter** (#42): second source adapter. Syncs SharePoint,
  OneDrive, Outlook Mail, Teams Messages, and OneNote into the knowledge
  base via Microsoft Graph API.
  - Delta Queries for incremental sync (all providers except OneNote,
    which uses timestamp-based sync).
  - OAuth2 Client Credentials (app-only) + Delegated Auth (OneNote,
    post-March-2025 Microsoft Graph policy).
  - Content extraction via Microsoft `markitdown` + format-specific
    fallbacks (python-docx, openpyxl, python-pptx, BeautifulSoup).
  - Site-level classification in YAML config.
  - Teams ↔ SharePoint deduplication (file attachments stored as refs only).
  - Resource Unit budget tracking + `$batch` API usage.
  - Config: `ingestion/office365.yaml` (example provided).
- **Shared document extraction** (`ingestion/content_extraction/`, #46) —
  `ContentExtractor` lifted out of the Office 365 adapter into a reusable
  module so all adapters + the `/extract` endpoint share one surface.
- **`POST /extract` endpoint** on the ingestion service (#46) — converts
  base64-encoded binary documents (PDF, DOCX, XLSX, PPTX, MSG, EML, RTF, ...)
  to text. Size-capped via `EXTRACT_MAX_BYTES` (default 25 MB) and bounded
  by `EXTRACT_TIMEOUT_SECONDS` (default 30 s).
- **Chat-path document attachments** in pb-proxy (#46,
  `/v1/chat/completions` and `/v1/messages`) — extracts `file`/`input_file`
  (OpenAI) and `document` (Anthropic) blocks via `/extract` before PII
  scanning and LLM forwarding.
- **GitHub adapter opt-in document ingestion** (#46) via
  `allow_documents: true` in `repos.yaml` — fetches Office/PDF files as
  bytes and runs them through the shared `ContentExtractor`. Ingested as
  `source_type="github-document"`.
- **New OPA policy `pb.proxy.documents`** (#46) — gates chat attachments by
  role, size, MIME type, and per-request file count. Data-driven via
  `data.json`.
- **Optional Tesseract OCR fallback** (#46) for scanned PDFs — activated at
  build time via `--build-arg WITH_OCR=true` plus runtime
  `OCR_FALLBACK_ENABLED=true`.
- **Prometheus metrics**: `pb_extract_requests_total`,
  `pb_extract_duration_seconds`, `pb_extract_bytes_in`,
  `pbproxy_documents_extracted_total`, `pbproxy_documents_extracted_bytes`.
- 42 new unit tests (content_extraction, /extract endpoint, pb-proxy
  document extraction, Anthropic document normalization) + 11 new OPA tests.

### Changed

- `ingestion/adapters/office365/content.py` is now a thin shim re-exporting
  from `ingestion.content_extraction` — fully backward compatible.
- `ingestion/requirements.txt` now hosts markitdown + Office document
  fallbacks (moved up from `office365/requirements.txt`) so all consumers
  (adapters + `/extract` endpoint) share one dependency surface.
- GitHub adapter's `BINARY_EXTENSIONS` split into `HARD_BINARY_EXTENSIONS`
  (images/archives — always blocked) and `DOCUMENT_EXTENSIONS` (opt-in via
  `allow_documents`). Legacy alias preserved for backward compatibility.
- Consolidated dependency version bumps across all services (#47):
  - Security floors: `pyjwt>=2.10`, `pyyaml>=6.0.2`, `httpx>=0.28`,
    `msal>=1.32` (Entra-ID fixes), `litellm>=1.80` (proxy).
  - OpenTelemetry unified across ingestion/pb-proxy/reranker/mcp-server at
    `>=1.27` (core) and `>=0.48b0` (instrumentation).
  - `torch>=2.6` in reranker for CVE coverage.
  - Worker requirements relaxed from hard pins to SemVer-safe ranges
    (`apscheduler>=3.11,<4.0` — 4.x is an incompatible rewrite,
    `python-dotenv>=1.2,<2.0`, `qdrant-client>=1.15,<2.0`, etc.).

### Fixed

- CI PR validation detects changes correctly across multi-commit pushes
  (#43) — use `BEFORE_SHA` instead of `HEAD^` for the change-detection
  baseline.
- `python-pptx<1.0` ceiling excluded the already-released 1.0.x series —
  corrected to `<2.0` (#47).

### Documentation

- GitHub adapter reference added and cross-linked with the Office 365
  adapter docs (#44).
- `docs/architecture.md` §2.9 Document Extraction — new section describing
  the shared extractor, policy gates, and OCR fallback.
- 4 new backlog tickets logged: B-50 (unified ingestion auth layer),
  B-51 (E2E test for chat document attachments), B-52 (ADR markitdown vs.
  Docling), B-53 (Grafana panels for extraction metrics).

## [0.4.0] - 2026-04-10

### Added

- GitHub Adapter: first source adapter for knowledge base ingestion from GitHub repositories (#39)
  - Incremental sync via commit SHA tracking (`repo_sync_state` table)
  - Configurable include/exclude path patterns, default binary/noise skip rules
  - PAT + GitHub App authentication (JWT → installation token)
  - Polling via pb-worker (configurable interval) + `POST /sync/{repo}` endpoint
  - Full pipeline: PII scan, OPA quality gate, embedding, context layers
  - Cascade deletion of removed files (Qdrant, PG, vault, graph)
  - Config: `ingestion/repos.yaml` (example provided)
  - 59 new unit tests, 2 new OPA tests (111 total)

## [0.3.1] - 2026-04-10

### Added

- README badges (CI, License, Docker, MCP) and corrected tool count (16 → 23)
- GitHub Issue Templates (bug report, feature request) and PR template
- SECURITY.md with vulnerability reporting policy
- SUPPORT.md pointing to Discussions, Issues, and Docs
- `scripts/quickstart.sh` for automated first-time setup with optional demo data seeding
- `docs/getting-started.md` — step-by-step tutorial with authentication guide
- `docs/mcp-tools.md` — all 23 MCP tools with parameters and access roles
- `docker-compose.ghcr.yml` — compose override for pre-built GHCR images
- `.github/workflows/release.yml` — automated GHCR image publishing and GitHub Releases on tag push
- `.github/dependabot.yml` — weekly dependency updates for pip, Docker, and GitHub Actions
- `.pre-commit-config.yaml` with ruff linter and formatter
- Locust load test for MCP search pipeline (`tests/load/`)
- CI security scanning: `pip-audit` (dependency vulnerabilities) + `bandit` (static analysis)
- CI coverage threshold enforcement (`--cov-fail-under=73`)

### Changed

- CLAUDE.md updated with new files, CI changes, and expanded pre-public checklist
- Quick Start in README references `quickstart.sh` and includes health verification step
- MCP client config examples now include Bearer token authentication

## [0.3.0] - 2026-04-09

### Added

- PII masking for graph_query/graph_mutate results via ingestion `/scan` endpoint (B-30)
- Metadata PII redaction in search_knowledge/get_code_context based on configurable field mapping and OPA `fields_to_redact` policy (B-31)
- `manage_policies` MCP tool for runtime OPA policy data management with JSON Schema validation (B-12)
- `boost_corrections` reranking parameter for user-corrected documents (B-13)
- OPAL integration for real-time policy sync from git repos (`--profile opal`) (B-10)
- CHANGELOG v0.1.0 and v0.2.0 entries (#8)

### Changed

- PipelineStep fallback in pb-proxy now matches shared/telemetry.py signature including `to_dict()` (B-20)
- BACKLOG.md fully closed out — all items completed or marked won't do

### Fixed

- Missing `pyyaml` dependency in mcp-server/requirements.txt
- EU flag emoji replaced with ⚖️ for cross-platform display in README
- CLAUDE.md: tool count, directory structure, components table, secrets list updated to match reality

## [0.2.0] - 2026-04-09

### Added

- EU AI Act compliance implementation (Art. 9, 11-15): risk management, technical documentation, transparency reporting, human oversight, accuracy/robustness monitoring, and pb-worker background service (#5, #6)

### Changed

- Translate all German comments, docstrings, and documentation to English (#7)

### Fixed

- Correct license reference in README from MIT to Apache 2.0 (#4)

## [0.1.0] - 2026-04-08

Initial public release of the Powerbrain Context Engine.

### Added

- MCP Server with 12 tools (search, query, ingest, graph, policy, classification)
- 3-stage search pipeline: Qdrant vector search, OPA policy filtering, Cross-Encoder reranking
- Configurable reranker backend (Powerbrain/TEI/Cohere) via strategy pattern
- OPA-controlled context summarization with LLM provider abstraction
- Data-driven OPA policies (access, privacy, rules, summarization, proxy) with JSON Schema validation
- Sealed Vault for GDPR-compliant PII pseudonymization (dual storage, HMAC tokens, purpose binding)
- PII Scanner (Microsoft Presidio) with configurable entity types and custom recognizers
- Knowledge Graph via Apache AGE (queries and mutations)
- Context Layers (L0/L1/L2) for progressive document loading
- Knowledge versioning with snapshots
- AI Provider Proxy with multi-MCP-server aggregation, SSE streaming, and per-provider key management
- Proxy authentication (ASGI middleware, pb\_ API keys, identity propagation)
- Docker Secrets support with env var fallback
- Optional TLS via Caddy reverse proxy
- Structured telemetry (OpenTelemetry tracing, Prometheus metrics, Grafana dashboards)
- Performance caches (embedding cache, OPA result cache, batch embedding)
- Evaluation and feedback loop
- Monitoring stack (Prometheus, Grafana, Tempo)
- CI workflows (GitHub Actions + Forgejo for internal use)
- Comprehensive documentation (architecture, deployment, scalability, GDPR, ADRs)

[0.4.0]: https://github.com/nuetzliches/powerbrain/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/nuetzliches/powerbrain/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/nuetzliches/powerbrain/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/nuetzliches/powerbrain/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/nuetzliches/powerbrain/releases/tag/v0.1.0
