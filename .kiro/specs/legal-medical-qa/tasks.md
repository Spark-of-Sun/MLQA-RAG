# Implementation Plan: legal-medical-qa (MVP to v3.1)

## Overview

The plan takes the existing MVP code in this repository to the v3.1 architecture in `design.md`, stage by stage,
following the design's "Migration path from MVP to v3.1" table. Each top-level task is one stage. Its sub-tasks
close the deviations (DEV-xx) the stage owns, and the last sub-task of each stage enables the stage's flags in
`contracts/features.toml`, deletes the MVP path the flag replaces (design Approach 3) and advances `STAGE` once the
gatekeeper attests twice (R-93, R-94). Those stage-close sub-tasks are deferred for now (see below). Kubernetes is
deferred: Compose networks stand in for network policies (Q-02, Q-40), and no task targets Kubernetes or Helm.

Languages: Python for services, libraries, tools and tests (pytest, Hypothesis); TypeScript for `frontend/`.
Property tests run against the real Compose stores (C1, R-89), use at least 100 examples (Property 1: at least
20,000 scenarios) and carry the tag `# Feature: legal-medical-qa, Property {n}: {title}`.

Tasks marked "pending Q-xx" implement the v3.1 default that the design states; confirm the open question before
starting that task.

### Execution order

Task IDs follow the stage layout below and are not renumbered (reports cite them). Work through them in this order
instead of document order:

1. **Verbose errors first:** task 0 (0.1 to 0.4), so every later debugging session shows the exact failure.
2. **Remaining product code, stage by stage:** 7.1, 7.6, 7.2, 7.8, 7.13 (Stage 3); 15.10 (Stage 7); 17.2
   (Stage 8); 19.1, 19.4, 19.5, 19.3, 19.8, 19.7 (Stage 9); 21.5. Each stage checkpoint means "existing tests still
   pass" after that stage's code; no new tests are written before all code is done.
3. **Missing §15 endpoints and screens (task 23):** 23.1 to 23.6 run in parallel (one area each: organization
   and invites, co-owner, account, workspace admin lists, documents, remaining §15), then 23.7 regenerates the
   OpenAPI document and frontend types and checks the build. Task 23 sits before the final checkpoint 22 in the
   document; the user approved its edits to `contracts/`.
4. **Mandatory tests, after all code is written:** 3.10 (Property 1, RLS against the access oracle), 5.5
   (Property 12, join code verification and rotation) and 15.8 (Property 28, only signed passing sentences are
   released). These are the security-critical tests and are not optional.
5. **Optional tests (`- [ ]*`):** run only if budget allows (including 23.8).
6. **Deferred items:** listed below; not required work now.

### Deferred (not now)

These tasks keep their IDs and carry a `(deferred)` suffix. Do not start them now. Stage closes are blocked by AWS
KMS, S3 Object Lock, the IMAP mailbox and CI attestations, and agents must not change `STAGE`, `gates/`,
`stages.toml` or `contracts/` (AGENTS.md global rule 5).

- CI/CD: GitHub workflows, attestations, release pipeline and CI-only checks. Task 1.4 is already done and gets no
  further work now; 1.10 (gatekeeper tests) and the CI part of 7.8 are deferred.
- Kubernetes, Helm and cluster deployment: no task; Compose only (Q-02, Q-40).
- Stage closes (attest twice, advance `STAGE`): 1.11, 3.20, 5.17, 7.15, 9.14, 11.6, 13.11, 15.13, 17.5, 19.10, 21.6.

## Tasks

- [x] 0. Verbose errors mode for local development
  - [x] 0.1 Add the `FRONTEND_VERBOSE_ERRORS` setting and the error envelope shape
    - Add `frontend_verbose_errors` to `Settings` in `libs/lmqa_models/src/lmqa_models/settings.py`, read from `FRONTEND_VERBOSE_ERRORS` in `load_settings()`; default on when `APP_ENV=local`, off otherwise, and forced off when `APP_ENV=production` regardless of the value
    - Define one shared error envelope model in `libs/lmqa_models` (for example `errors.py`): always `detail`; when verbose is on, also `status`, `code` (stable snake_case, for example `not_found`, `step_up_required`, `rate_limited`, `internal_error`), `endpoint` (method and route path, no query string) and `request_id`
    - Document the key in `.env.example` (name and meaning only, no value changes to `.env`)
    - _Requirements: 2.6, 16.10, 60.5, 99_
  - [x] 0.2 Make the gateway error envelope carry verbose detail, gated by the setting
    - Add a request-id middleware in `services/gateway/src/gateway/app.py`: accept an incoming `X-Request-Id` only if it is a valid UUID, otherwise generate one; set it on every response and bind it to log records; reuse it as the SSE `meta` `request_id` in `stream.py` when present
    - Route every handler (`ServiceError`, `ConfigError`, `psycopg.OperationalError`, `LimiterUnavailable`, `QuotaExceeded`, `StepUpRequired`, `HTTPException`, request validation errors) and a new catch-all `Exception` handler through the envelope from 0.1; with verbose off the body stays exactly as today
    - With verbose on, 5xx responses may add the exception type and message, passed through `lmqa_security.redact_text`/`redact_value`; never include tokens, cookies, passwords, join codes, `.env` values or document, question or answer text
    - Keep the security-relevant invariants in both modes: out-of-scope and forbidden IDs still return a body identical to missing (same `code`, no extra fields), the join-code failure stays "code invalid or expired" with the true reason only in audit, and SSE `error` events carry `code` and `request_id` when verbose is on
    - _Requirements: 2.2, 2.6, 2.7, 16.8, 16.10, 48.8, 60.5_
  - [x] 0.3 Forward request ids and verbose errors through the BFF
    - In `frontend/src/app/api/backend/[...path]/route.ts`: generate an `X-Request-Id` per request, send it to the gateway, pass the gateway's `x-request-id` response header back to the browser
    - Read `FRONTEND_VERBOSE_ERRORS` and `APP_ENV` server-side only (same defaults and production force-off as 0.1); the BFF's own errors (404 bad path, 403 cross-site, 401 not signed in, 502 gateway unreachable) use the same envelope when verbose is on, with the fetch failure cause redacted
    - Expose the resolved flag to client components from a server component (root or app layout) through a small React context provider; never through a `NEXT_PUBLIC_*` variable and never with any other setting
    - _Requirements: 16.10, 80, 82_
  - [x] 0.4 Show exact errors in the UI when verbose is on
    - Extend `ApiError` and the `errors` middleware in `frontend/src/lib/api-client.ts` to keep `status`, `code`, `detail`, `endpoint` and `request_id` from the envelope or the `x-request-id` header; keep `errorMessage(e)` output unchanged when verbose is off
    - Add one shared error-details component (next to `<Alert>` in `frontend/src/components/ui.tsx`) that shows status, code, detail, endpoint and request id when verbose is on, and use it in the existing `setError(errorMessage(e))` sites (onboarding, library, code panel, governance center, chat) and in presigned upload failures (`frontend/src/lib/upload.ts`)
    - SSE: in `frontend/src/lib/answer-stream.ts`, carry status, code, detail and the `meta` `request_id` into `onError` for non-OK responses, `error` events and lost connections; pass `onMeta` from `frontend/src/components/chat/streaming-chat.tsx`
    - Before rendering, mask values that look like join codes, JWTs, bearer tokens or emails (mirror the `lmqa_security.redact` patterns in a small TypeScript helper)
    - _Requirements: 16.9, 16.10, 48.9, 80, 82_
  - [ ]* 0.5 Write unit tests for verbose errors
    - Verbose off leaves bodies unchanged; `APP_ENV=production` forces off; 404 bodies for forbidden and missing stay identical in both modes; join-code failure stays uniform; redaction removes tokens, codes and emails from verbose 5xx detail; frontend helper masks the same patterns (vitest)
    - _Requirements: 2.6, 16.8, 16.10, 60.5_

- [ ] 1. Stage 0: Toolchain, CI and repository baseline
  - [x] 1.1 Tighten ruff and fix findings
    - Set `select = ["ALL"]` and line length 100 in `pyproject.toml`; fix findings across `libs/`, `services/`, `tools/`, tests
    - _Requirements: 91.1, 85; closes DEV-33 (ruff part)_
  - [x] 1.2 Make pyright blocking and add coverage and test-taxonomy settings
    - `pyright` blocking under the `full` profile; `fail_under` coverage and mutation thresholds; stage and kind markers; add `pytest-asyncio`, Schemathesis and Playwright dev dependencies
    - _Requirements: 90, 92, 93; closes DEV-33_
  - [x] 1.3 Move migrations to Alembic
    - Add an Alembic environment in `libs/lmqa_db`; existing SQL files 0001 to 0005 become revisions executed with `op.execute`; replace `migrate.py` entry point (KD-12)
    - _Requirements: 78, 85; closes DEV-49_
  - [x] 1.4 Add CI workflows `ci`, `gates`, `isolation`, `nightly-live`, `security`, `release` under `.github/workflows` (pending Q-03)
    - _Requirements: 85, 93; closes DEV-36_
  - [x] 1.5 Pin every image in `compose.yaml` by digest, including `grafana/otel-lgtm`, and add a static check that fails on an unpinned image
    - _Requirements: 85; closes DEV-44_
  - [x] 1.6 Bring the corpus to Appendix B minimums
    - Extend `corpus/manifest.toml` to 150 legal and 150 medical documents with format quotas; delete fixtures not in the manifest (Q-20); `tools/load_corpus` loads through the real onboarding and upload APIs
    - _Requirements: 89, 98; closes DEV-37, DEV-42_
  - [x] 1.7 Remove the demo token signer from `make demo` and `make demo-web` and any local path that signs identity tokens
    - _Requirements: 27, 89; closes DEV-35_
  - [x] 1.8 Extend `tools/gatekeeper.py` and `make doctor`
    - Gatekeeper: twice-in-a-row rule, CI-signed attestations, profiles, flag-to-gate binding; doctor: dependency and cross-component compatibility checks
    - _Requirements: 86, 87, 93_
  - [x] 1.9 Repository hygiene
    - Un-ignore `.kiro` and `project-blueprint` in `.gitignore` (Q-15); README cites v3.1; rebaseline `STAGE` under the `full` profile (Q-16)
    - _Requirements: 88, 94; closes DEV-43, DEV-45, DEV-50_
  - [ ]* 1.10 Write unit tests for the gatekeeper twice-in-a-row rule, the unpinned-image check and doctor (deferred)
    - _Requirements: 85, 86, 93_
  - [~] 1.11 Close Stage 0: run the Stage 0 gate under `full`, record the attestation, keep `STAGE = 0` as the attested baseline (deferred)
    - _Requirements: 93, 94_

- [x] 2. Checkpoint - Stage 0
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 3. Stage 1: Schema, RLS, access decision, field encryption and audit chains
  - [x] 3.1 Apply migrations 0006 to 0008 as Alembic revisions and create the role model
    - One `NOBYPASSRLS` non-owner role per service (design "Database roles"); non-login `policy_helper` owns `SECURITY DEFINER` helpers; `super_admin` policy set limited to the §5.3 tables; remove the `lmqa_system` pool; `lmqa_db.connect(service)` and `scoped(pool, claims)` with `SET LOCAL app.*`
    - _Requirements: 3.1, 3.3, 29, 32, 79; closes DEV-13, DEV-38, DEV-48_
  - [x] 3.2 Tenancy and membership schema
    - Membership states `pending_approval`, `active`, `rejected`, `suspended`, `removed`; unique live index over `pending_approval`, `active`, `suspended` (Q-23); CHECK `approver_id <> user_id`; no role-update path; workspace `pending → provisioning → active`
    - _Requirements: 1.3, 1.4, 1.7, 78; closes DEV-17 (schema part)_
  - [x] 3.3 Lifecycle machines as data
    - Transition tables and triggers generated from `contracts/state-machines.yaml`; `lmqa_models.Machine.load` and `Machine.check` raising `IllegalTransition`; reject membership changes made by the member
    - _Requirements: 10.2, 10.4, 10.5, 10.6_
  - [x] 3.4 Access decision rules 1 to 8 (pending Q-05, Q-37)
    - `app_can_read` implements §5.4 rules 1 to 8 only; migrate out rules 7a and 7b, `workspace` visibility and `document_shares`; enable matters, grants (`max_tier`, `expires_at`), walls, emergency access and break-glass from behind `matters_walls_tiers`; upload tier ceiling; walls bump `scope_hash` and `scope_version` in `principal_v`
    - _Requirements: 4.1, 4.5, 4.6, 5.3, 5.4, 6.2, 6.4, 6.9, 6.10, 7, 8; closes DEV-14, DEV-15_
  - [x] 3.5 Align `lmqa_testing.oracle.can_read` to rules 1 to 8 and add `lmqa_testing.strategies` (worlds, principals, codes, sentences with numbers and tags, audit event sequences, timed attempt sequences)
    - _Requirements: 4.1, 95_
  - [x] 3.6 Freeze MVP-only features (chats with LLM query planning, profiles, named shares, workspace visibility, usage counts, public site, LLM re-ranker, quota rotation) behind flags that stay off and outside the access decision (pending Q-04, Q-39)
    - _Requirements: 4.1, 39; DEV-21 stays open until Q-04 is answered_
  - [x] 3.7 Field encryption through `lmqa_keys` (pending Q-36)
    - Workspace content keys, document keys, workspace-month audit keys, cache keys; AES-256-GCM with scope AAD on titles, chunk text, questions, answers and contact fields; key rotation keeps old ciphertext readable; OpenBao in local key mode; one-time re-encryption job, then drop plaintext columns
    - _Requirements: 51, 53, 59; closes DEV-09 (columns)_
  - [x] 3.8 Audit chains
    - One chain per workspace plus an organization control chain; monthly partitions; checkpoints on partition detach; HPKE sealing to the workspace-month key in `lmqa_audit.append`; UPDATE and DELETE rejected by trigger
    - _Requirements: 60.2, 60.4, 61.1, 61.5; closes DEV-18_
  - [x] 3.9 Redaction: `lmqa_security.redact` covers code, token and content fields; audit metadata builders accept no free text
    - _Requirements: 16.10, 60.5_
  - [x] 3.10 Write property test for RLS against the oracle (mandatory, after all code)
    - **Property 1: RLS equals the access oracle** (at least 20,000 scenarios)
    - **Validates: Requirements 3.1, 3.4, 4.1, 4.5, 4.6, 5.4, 6.2, 6.9, 7, 8**
  - [ ]* 3.11 Write property test for cross-scope foreign keys
    - **Property 4: Cross-scope references are rejected**
    - **Validates: Requirements 1.3, 1.4**
  - [ ]* 3.12 Write property test for the upload tier ceiling
    - **Property 9: Upload tier ceiling**
    - **Validates: Requirements 5.3**
  - [ ]* 3.13 Write property test for live memberships
    - **Property 16: One live membership per user**
    - **Validates: Requirements 1.7**
  - [ ]* 3.14 Write property test for lifecycle transitions
    - **Property 17: Lifecycle transitions match the declaration**
    - **Validates: Requirements 10.2, 10.4, 10.5, 10.6, 41, 66**
  - [ ]* 3.15 Write property test for field encryption
    - **Property 31: Encryption round trip and scope binding** (fields and rotation; objects added in 9.2)
    - **Validates: Requirements 51, 53**
  - [ ]* 3.16 Write property test for sealed audit payloads
    - **Property 32: Sealed audit payloads**
    - **Validates: Requirements 60.2, 60.4**
  - [ ]* 3.17 Write property test for audit chain integrity
    - **Property 33: Audit chain integrity**
    - **Validates: Requirements 58, 61.1, 61.5**
  - [ ]* 3.18 Write property test for sensitive text in metadata and logs
    - **Property 35: No sensitive text in metadata or logs**
    - **Validates: Requirements 16.10, 60.5**
  - [ ]* 3.19 Write unit tests for policy catalog and defaults
    - No document or chunk policy for `super_admin` or operator roles; every runtime role `NOBYPASSRLS`; CHECK constraints; `admin_can_read_private = false`; emergency daily limit; break-glass session expiry
    - _Requirements: 3.3, 7, 8, 32, 79_
  - [~] 3.20 Close Stage 1: enable Stage 1 flags, delete the replaced MVP access paths, attest twice and advance `STAGE` (deferred)
    - _Requirements: 93, 94_

- [x] 4. Checkpoint - Stage 1
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 5. Stage 2: Identity, onboarding, join codes, step-up and sessions
  - [x] 5.1 Auth0 configuration as code in `infra/auth0`
    - Organizations; `main` audience requires an organization and `onboarding` denies one; auth-strength names `passkey`, `webauthn_mfa`, `otp_mfa`, `password` in `lmqa_auth`; Management API credentials held only by identity-worker
    - _Requirements: 19, 21, 25; closes DEV-10, DEV-41_
  - [x] 5.2 Organization creation and provisioning saga
    - `create_organization` creates the organization `pending` and starts the saga; required `deployment_type` and `data_region`; retry with backoff and compensation on permanent failure (pending Q-31)
    - _Requirements: 12; closes DEV-16, DEV-40_
  - [x] 5.3 Join code generation, storage and verification
    - Crockford Base32, 8-character lookup ID, Luhn mod 32 check; HMAC under a versioned pepper; lookup by ID and constant-time compare; rotation; uniform failure message with the true reason in audit; uses counted once per created membership
    - _Requirements: 16.1, 16.2, 16.5, 16.6, 16.8, 16.12_
  - [ ]* 5.4 Write property test for join code format
    - **Property 11: Join code format**
    - **Validates: Requirements 16.1**
  - [x] 5.5 Write property test for code verification and rotation (mandatory, after all code)
    - **Property 12: Join code verification round trip and rotation**
    - **Validates: Requirements 16.2, 16.5, 16.6**
  - [x] 5.6 Move code-attempt limits and the per-lookup-ID breaker to Valkey (Q-33 defaults: 5 per user per 15 min, 20 per IP per hour, breaker 10 in 15 min)
    - _Requirements: 16.7; closes DEV-27 (identity part)_
  - [ ]* 5.7 Write property test for code-attempt limits
    - **Property 13: Code-attempt limits**
    - **Validates: Requirements 16.7**
  - [ ]* 5.8 Write property test for the uniform failure message
    - **Property 14: Uniform failure message**
    - **Validates: Requirements 16.8**
  - [ ]* 5.9 Write property test for code use counting
    - **Property 15: Code use counting**
    - **Validates: Requirements 16.12**
  - [x] 5.10 Onboarding flows
    - Common onboarding entry; admin joins an organization; tenant joins a workspace; owner-linked admin identities; co-owner; SSO automatic membership; membership machines use §6.2 states and `remove`
    - _Requirements: 9, 11, 13, 14, 15, 26; closes DEV-17, DEV-19 (co-owner part)_
  - [x] 5.11 Lifecycle events and cascades: admin suspension moves active tenants to `suspended` with `workspace_frozen`
    - _Requirements: 17; closes DEV-47_
  - [ ]* 5.12 Write property test for the suspension cascade
    - **Property 19: Suspension cascade**
    - **Validates: Requirements 17**
  - [x] 5.13 Per-role step-up in `contracts/authz-matrix.yaml` and a Gateway step-up decision (300 s, required strength) for code generation and rotation, approvals, removals, policy changes and governance approvals
    - _Requirements: 2.5, 24; closes DEV-29_
  - [ ]* 5.14 Write property test for the step-up decision
    - **Property 7: Step-up decision**
    - **Validates: Requirements 2.5, 24**
  - [x] 5.15 Frontend BFF sessions in Valkey by default with an opaque session ID; privileged 15 min idle / 8 h, tenants 30 min / 12 h
    - _Requirements: 20, 21; closes DEV-11, DEV-28_
  - [ ]* 5.16 Write integration tests against the Auth0 test tenant: login, two audiences, step-up, Management API isolation, SSO
    - _Requirements: 19, 20, 21, 24, 25, 26, 27_
  - [~] 5.17 Close Stage 2: enable Stage 2 flags, delete replaced MVP paths, attest twice and advance `STAGE` (deferred)
    - _Requirements: 93, 94_

- [x] 6. Checkpoint - Stage 2
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 7. Stage 3: Separate deployables and internal trust
  - [x] 7.1 Split the Gateway process into the nine deployables on Compose
    - `infra/docker/service.Dockerfile` with a target per service; per-service DB role, DSN and credentials; networks `edge`, `control`, `data`, `ops`, `stores` with no store host ports outside local (pending Q-02, Q-40); pooled stores by default with a per-organization silo setting
    - _Requirements: 29, 40, 83, 84; closes DEV-01_
    - Unverified: see reports/task-7.1.md ## Discrepancy / limits (eight service images found, not nine; never built together)
  - [x] 7.2 Remove the `gateway` exclusion from the import-linter contract and add contracts: no Qdrant client outside `lmqa_vectorstore`, no generative LLM client in the Validator
    - Run after 7.6, once the Gateway no longer imports the other services in-process
    - _Requirements: 84_
  - [x] 7.3 Context tokens and signer certificates in `lmqa_auth`
    - `ContextTokenMinter.mint` from `principal_v` (`scope_hash`, `scope_version`, `pv`, `auth_strength`); KMS trust root and signer certificates; 60 s lifetime; `jti` replay store in Valkey for state-changing calls
    - _Requirements: 28.1, 28.3; closes DEV-12 (token part)_
  - [ ]* 7.4 Write property test for context tokens
    - **Property 20: Context token round trip and rejection**
    - **Validates: Requirements 28.1, 28.3**
  - [x] 7.5 Gateway token verification: check `azp`, `org_id` against the active membership, deny and alert on role-claim mismatch (Q-10)
    - _Requirements: 22; closes DEV-30_
  - [x] 7.6 Replace the in-process `Services` object with HTTP clients that send a Context_Token per call; Gateway DB access limited to `principal_v` and `audit_append`; scope taken only from the verified token and the database
    - Propagate the `X-Request-Id` from 0.2 on every internal call so verbose errors keep one id end to end
    - _Requirements: 1.10, 28; closes DEV-12_
  - [ ]* 7.7 Write property test for scope injection
    - **Property 6: Scope comes only from the verified token and the database**
    - **Validates: Requirements 1.10**
  - [x] 7.8 §15 API paths
    - Rename routes to §15; matrix, `contracts/openapi/` and code drift checked at Gateway start (the CI drift check is deferred); unlisted role or out-of-scope ID returns 404 identical to missing; status codes per Q-24 and Q-25
    - Changing `contracts/` needs the user's approval (AGENTS.md global rule 5); ask before editing the matrix or OpenAPI files
    - _Requirements: 2.2, 2.3, 2.6, 2.7, 70, 71, 72, 73, 74, 75, 76, 77; closes DEV-26_
  - [ ]* 7.9 Write property test for indistinguishable 404s
    - **Property 8: Forbidden and out-of-scope answers are indistinguishable from missing**
    - **Validates: Requirements 2.2, 2.6, 2.7**
  - [x] 7.10 Valkey rate limits, hierarchical quotas (organization, workspace, user) and idempotency keys in the Gateway
    - _Requirements: 64, 70; closes DEV-27_
  - [ ]* 7.11 Write property test for idempotency
    - **Property 39: Idempotent state-changing calls**
    - **Validates: Requirements 70**
  - [ ]* 7.12 Write property test for hierarchical quotas
    - **Property 40: Hierarchical quotas**
    - **Validates: Requirements 64**
  - [x] 7.13 Revocation pub/sub subscriber that closes open streams, with the 5 s / 15 s fallback; `GET /v1/health` returns liveness only; fail closed when KMS, Valkey, Qdrant or PostgreSQL is down
    - _Requirements: 23, 34; closes DEV-39_
  - [ ]* 7.14 Write contract and integration tests: Schemathesis over `contracts/openapi/`, revocation SLO, open-stream cut, fail-closed with dependencies stopped
    - _Requirements: 23, 34, 70, 71, 72, 73, 74, 75, 76, 77_
  - [~] 7.15 Close Stage 3: enable Stage 3 flags, delete the in-process wiring, attest twice and advance `STAGE` (deferred)
    - _Requirements: 93, 94_

- [x] 8. Checkpoint - Stage 3
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 9. Stage 4: Ingestion, objects, embeddings and index consistency
  - [x] 9.1 `lmqa_objectstore` S3 adapter (SeaweedFS locally) replacing local disk; per-document key encryption; quarantine prefix; `presign_put`, `get`, `promote`
    - _Requirements: 52; closes DEV-09 (objects)_
  - [ ]* 9.2 Extend the Property 31 test to objects
    - **Property 31: Encryption round trip and scope binding** (object case)
    - **Validates: Requirements 52**
  - [x] 9.3 Two-step presigned upload owned by ingestion into the quarantine prefix; remove storage access from the Gateway
    - _Requirements: 41; closes DEV-22_
  - [x] 9.4 Procrastinate worker with signed job envelopes and fair-share slots, replacing the `Ingestor` thread pool
    - _Requirements: 30, 38; closes DEV-23_
  - [ ]* 9.5 Write property test for job envelopes
    - **Property 21: Job envelope integrity**
    - **Validates: Requirements 30**
  - [x] 9.6 Document lifecycle `uploading → scanning → parsing → (ocr_review) → indexing → indexed` with side exits; ClamAV and OCR enabled; malware to `quarantined`, low OCR confidence to `ocr_review`
    - _Requirements: 41, 42; closes DEV-20, DEV-24_
  - [x] 9.7 Token-based chunker (40 / 300 to 700 / 1,200) with §11.2 chunk kinds, page range, section and span
    - _Requirements: 43; closes DEV-25_
  - [x] 9.8 Self-hosted embedding adapter as default in `lmqa_vectorstore` (pending Q-06); third-party provider only when the organization configures it; `embedding_cache` keyed by `(org_id, workspace_id, model, text_sha256)`
    - _Requirements: 33, 38, 50; closes DEV-03, DEV-04_
  - [ ]* 9.9 Write property test for scoped keys and payloads
    - **Property 5: Every key and payload carries its scope**
    - **Validates: Requirements 1.2, 33, 38**
  - [x] 9.10 `index_outbox` trigger in the same transaction as scope changes; indexer and reconciler on Qdrant through `lmqa_vectorstore.update_payload` and `delete_by_filter`
    - _Requirements: 36.1, 36.2, 36.4_
  - [ ]* 9.11 Write property test for outbox and reconciler convergence
    - **Property 36: Outbox and reconciler converge to PostgreSQL**
    - **Validates: Requirements 36.1, 36.2, 36.4**
  - [ ]* 9.12 Write property test for walls
    - **Property 10: Walls change scope, not content**
    - **Validates: Requirements 6.4, 6.10**
  - [ ]* 9.13 Write unit tests for quarantine, OCR thresholds and chunk kinds
    - _Requirements: 41, 42, 43_
  - [~] 9.14 Close Stage 4: enable Stage 4 flags, delete the thread pool and local-disk paths, attest twice and advance `STAGE` (deferred)
    - _Requirements: 93, 94_

- [x] 10. Checkpoint - Stage 4
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 11. Stage 5: Retrieval on Qdrant and the retrieval ledger
  - [x] 11.1 `lmqa_vectorstore.build_filter(principal)` mirroring rules 1 to 8, always constraining `org_id` and `workspace_id`, excluding walled matters, raising `NoFilter`; the >256-grant fallback (pending Q-07)
    - _Requirements: 4.4, 6.3, 35.2, 35.6_
  - [ ]* 11.2 Write property test for the vector filter
    - **Property 2: Vector filter is a superset of RLS and excludes walls**
    - **Validates: Requirements 4.4, 6.3, 35.2**
  - [x] 11.3 Retrieval service on Qdrant
    - Candidates via `build_filter`; re-fetch under RLS, drop refused IDs and count the mismatch; sole writer of `retrieval_records` with request-local aliases; 403 on `NoFilter`; remove ledger writes from the Gateway; pgvector kept only as the ADR 0004 fallback
    - _Requirements: 31, 35.4, 36.3, 44; closes DEV-02, DEV-46_
  - [ ]* 11.4 Write property test for retrieval output
    - **Property 3: Retrieval output is a subset of RLS**
    - **Validates: Requirements 35.4, 36.3, 44**
  - [ ]* 11.5 Write unit tests for the >256-grant fallback and the 403 on `NoFilter`
    - _Requirements: 35_
  - [~] 11.6 Close Stage 5: enable Stage 5 flags, delete the pgvector request path, attest twice and advance `STAGE` (deferred)
    - _Requirements: 93, 94_

- [x] 12. Checkpoint - Stage 5
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 13. Stage 6: Generation, prompt protocol, budgets and cache
  - [x] 13.1 `[chunk_N]` citation tag formatter and parser as one shared module; prompt templates use aliases `chunk_1..n` (pending Q-12)
    - _Requirements: 46, 47.1; closes DEV-07_
  - [ ]* 13.2 Write property test for the tag grammar
    - **Property 23: Citation tag grammar round trip**
    - **Validates: Requirements 46, 47.1**
  - [x] 13.3 Generation reads ledger and chunks under RLS and puts only request-local aliases in prompts
    - _Requirements: 31.2, 31.4_
  - [ ]* 13.4 Write property test for ledger isolation
    - **Property 22: Ledger isolation and aliases**
    - **Validates: Requirements 31.2, 31.4**
  - [x] 13.5 Provider tokenizer counts and guarded compression; per-organization provider, key and budget; 1,500-token output cap; no cross-provider fallback unless configured; remove global `LLM_FALLBACK_MODELS`
    - _Requirements: 45, 50; closes DEV-31, DEV-32_
  - [ ]* 13.6 Write property test for the token budget
    - **Property 38: Token budget**
    - **Validates: Requirements 45**
  - [x] 13.7 Scoped semantic answer cache keyed by scope hash
    - _Requirements: 37_
  - [ ]* 13.8 Write property test for the answer cache
    - **Property 37: Scoped answer cache**
    - **Validates: Requirements 37**
  - [x] 13.9 Remove the `entailment` and `plan_query` LLM calls from the query path; prompt and model lifecycle (versioned, pinned); prompt-injection controls
    - _Requirements: 39, 49_
  - [ ]* 13.10 Write live-model prompt-injection tests with floors in `eval/floors.toml`
    - _Requirements: 39_
  - [~] 13.11 Close Stage 6: enable Stage 6 flags, delete `[S1]` tags and estimated token counts, attest twice and advance `STAGE` (deferred)
    - _Requirements: 93, 94_

- [x] 14. Checkpoint - Stage 6
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 15. Stage 7: Deterministic validator and gated delivery
  - [x] 15.1 Validator V1 to V8 only (pending Q-13)
    - V1 `[chunk_N]` grammar; V2 ledger membership; V3 content hash; V4 uncited claims; V5 normalizer for units, thousands separators and dates; V6 pinned ONNX NLI (weights hash, CPU, fixed batch size, threshold from `eval/floors.toml`); V7 canonical refusal; V8 tag resolution; remove the Q and L checks and the LLM entailment pass
    - _Requirements: 43, 47, 100; closes DEV-05, DEV-06_
  - [ ]* 15.2 Write property test for ledger binding
    - **Property 24: Citations bind to the ledger**
    - **Validates: Requirements 47.2, 47.3, 47.8, 43**
  - [ ]* 15.3 Write property test for numeric fidelity
    - **Property 25: Numeric fidelity under normalization**
    - **Validates: Requirements 47.5**
  - [ ]* 15.4 Write property test for uncited claims and refusals
    - **Property 26: Uncited claims and refusals**
    - **Validates: Requirements 47.4, 47.7, 100**
  - [ ]* 15.5 Write property test for validator determinism
    - **Property 27: Validator determinism**
    - **Validates: Requirements 47.9**
  - [x] 15.6 Sign verdicts with the KMS-certified ephemeral key over (`request_id`, `sentence_sha256`, `outcome`, `checks`)
    - _Requirements: 48.1_
  - [x] 15.7 Gateway `sentence_gated` delivery as default
    - `query_flow.py` becomes an orchestrator over HTTP clients; forward deltas to the Validator; release a sentence only with a verified passing Verdict after `segment.released` commits; strip marker on failure; `buffered` only with `regenerate` (2 retries); `query.completed` with sealed payload; abort on audit failure or `pv` mismatch
    - _Requirements: 48.1, 48.2, 48.3, 48.4, 48.5, 48.6, 48.7, 48.8; closes DEV-08_
  - [x] 15.8 Write property test for gated release (mandatory, after all code)
    - **Property 28: Only signed passing sentences are released**
    - **Validates: Requirements 48.1, 48.3, 48.4, 48.5, 48.6**
  - [ ]* 15.9 Write property test for write-ahead audit
    - **Property 29: Write-ahead audit**
    - **Validates: Requirements 48.7, 48.8**
  - [x] 15.10 SSE serializer and `Last-Event-ID` resume buffer in Valkey
    - SSE `error` events use the error envelope from 0.2 (verbose fields only when the setting is on)
    - _Requirements: 48.9, 48.10_
  - [ ]* 15.11 Write property test for SSE round trip and resume (Python against the Gateway serializer; `fast-check` pending Q-38)
    - **Property 30: SSE round trip and resume**
    - **Validates: Requirements 48.9, 48.10, 82**
  - [ ]* 15.12 Write live NLI calibration tests on human-labeled pairs with floors in `eval/floors.toml`
    - _Requirements: 47.11_
  - [~] 15.13 Close Stage 7: enable Stage 7 flags, delete whole-answer in-process validation, attest twice and advance `STAGE` (deferred)
    - _Requirements: 93, 94_

- [x] 16. Checkpoint - Stage 7
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 17. Stage 8: Frontend
  - [x] 17.1 Replace custom SSE parsing with `eventsource-parser` (Q-17) and add a typed client from `openapi-typescript` plus `openapi-fetch`
    - _Requirements: 80, 82; closes DEV-34 (client part)_
  - [x] 17.2 Adopt shadcn/ui and implement the §17.1 route table and role routing, including key surfaces
    - Keep the shared error-details component from 0.4 when moving screens to shadcn/ui
    - _Requirements: 80, 81_
  - [x] 17.3 Strict CSP without `unsafe-inline`, Trusted Types, no inline scripts; invite codes in the URL fragment; `Referrer-Policy: no-referrer`
    - _Requirements: 16.9, 82; closes DEV-34_
  - [ ]* 17.4 Write Playwright tests for role routing, CSP, streaming torture cases, the browser SSE parser and accessibility
    - _Requirements: 80, 81, 82_
  - [~] 17.5 Close Stage 8: enable Stage 8 flags, attest twice and advance `STAGE` (deferred)
    - _Requirements: 93, 94_

- [x] 18. Checkpoint - Stage 8
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 19. Stage 9: Governance, operator plane, audit service and key lifecycle
  - [x] 19.1 Governance requests with two-person approval, step-up, waiting windows, expiry and sealing; KeyGuard as the only disable or destroy path
    - _Requirements: 3.6, 54, 55, 73_
    - Unverified: see reports/task-19.1.md ## Discrepancy / limits (implementation found, no dedicated tests)
  - [ ]* 19.2 Write property test for governance requests
    - **Property 18: Governance requests respect two persons and windows**
    - **Validates: Requirements 3.6, 54, 55**
  - [x] 19.3 Successor transfer and owner recovery effects registered in `worker.build`
    - _Requirements: 18, 69; closes DEV-19_
    - Unverified: see reports/task-19.3.md ## Discrepancy / limits (implementation found, no dedicated tests)
  - [x] 19.4 Ops service on its own ingress and identity provider: operator roles, JIT access types and limits, prohibitions, reaching identity only through the internal API
    - _Requirements: 66, 67, 68, 76_
    - Unverified: see reports/task-19.4.md ## Discrepancy / limits (implementation found, no dedicated tests; services/ops has no tests/)
  - [x] 19.5 Audit service reads with read scopes; audit-anchor writes the hourly Merkle root of chain heads to the Object Lock bucket with inclusion proofs
    - Code runs against SeaweedFS locally; the real S3 Object Lock bucket is a deferred dependency
    - _Requirements: 61.3, 62_
    - Unverified: see reports/task-19.5.md ## Discrepancy / limits (implementation found, no dedicated tests; services/audit has no tests/)
  - [ ]* 19.6 Write property test for anchoring
    - **Property 34: Anchor root covers all chain heads**
    - **Validates: Requirements 61.3**
  - [x] 19.7 Retention worker, shredding and tombstone ledger, organization destruction ritual, backup, restore and escrow drills as automated jobs
    - _Requirements: 56, 57, 58, 61_
    - Unverified: see reports/task-19.7.md ## Discrepancy / limits (implementation found, no dedicated tests)
  - [x] 19.8 Detection signals and alert rules
    - _Requirements: 63_
    - Unverified: see reports/task-19.8.md ## Discrepancy / limits (implementation found, no dedicated tests)
  - [ ]* 19.9 Write unit and example tests for wall lift, successor transfer, owner recovery, notifications and the destruction ritual
    - _Requirements: 6, 18, 56, 69_
  - [~] 19.10 Close Stage 9: enable Stage 9 flags, attest twice and advance `STAGE` (deferred)
    - _Requirements: 93, 94_

- [x] 20. Checkpoint - Stage 9
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 21. Stages 10 and 11: Verification suites
  - [ ]* 21.1 Isolation suite across every output channel (responses, SSE, cache, logs, audit, errors)
    - _Requirements: 95_
  - [ ]* 21.2 k6 load test scripts for the §20 budgets
    - _Requirements: 96_
  - [ ]* 21.3 Chaos tests that stop real dependencies and revoke keys, plus recurring-control checks
    - _Requirements: 34, 97_
  - [ ]* 21.4 Evaluation sets from the corpus and floors in `eval/floors.toml`
    - _Requirements: 98, 100_
  - [x] 21.5 Configuration catalog and a check for production policy minimums
    - Include `FRONTEND_VERBOSE_ERRORS` and check that it is off when `APP_ENV=production`
    - _Requirements: 99_
  - [~] 21.6 Close Stages 10 and 11: attest twice and advance `STAGE` (deferred)
    - _Requirements: 93, 94_

- [x] 23. Missing §15 endpoints and screens
  - Each code sub-task delivers its whole slice: the owning service (identity, ingestion, retrieval, audit or ops), the Gateway route, the HTTP client in `services/gateway/src/gateway/clients/`, the in-process path in `services/gateway/src/gateway_inprocess/`, its rows in `contracts/authz-matrix.yaml` and the frontend screen, with failures shown through the shared `ErrorAlert` (`frontend/src/components/ui.tsx`). The user approved editing `contracts/` for this task (AGENTS.md global rule 5 otherwise applies)
  - To keep 23.1 to 23.6 parallel with minimal file overlap: each puts its Gateway routes in a new module `services/gateway/src/gateway/routes/<area>.py` exposing `register_<area>_routes(app, svc, P)`, called with one line from `register_production_routes` in `services/gateway/src/gateway/production.py`; its identity routes in a new `services/identity/src/identity/<area>_api.py` router included with one line in `identity/api.py`; its in-process adapter in a new `services/gateway/src/gateway_inprocess/<area>.py` attached with one line in `gateway_inprocess/production.py`; its matrix rows in its own commented block (`# Task 23.n: ...`) appended to `contracts/authz-matrix.yaml`; and its frontend code in new component files, mounted with a small edit in the existing page or component
  - Reserved migration numbers (SQL in `db/migrations/`, Alembic revision in `libs/lmqa_db/src/lmqa_db/migrations/versions/`, policies in `db/policies/`, grants in `db/roles/grants.sql`): 0029 (23.1), 0030 (23.2), 0031 (23.3), 0032 (23.4), 0033 (23.5), 0034 (23.6). A sub-task that needs no migration leaves its number unused; 23.7 fixes the Alembic `down_revision` chain
  - Every route follows R-70: opaque UUIDs, no `org_id` or `workspace_id` in path, query or body, `Idempotency-Key` on state-changing calls, 404 identical to missing for unlisted roles, disabled features and out-of-scope IDs, step-up where the matrix says so. Routes §15 does not name carry the matrix comment `# not in §15`. Gate each route with the existing flag in `contracts/features.toml` that owns the feature (for example `matters_walls_tiers`, `governance_requests`, `malware_scan_ocr`, `operator_plane`); add a flag only when none fits. Audit metadata carries reason codes and IDs only; free text goes to the sealed payload (R-60.5)
  - None of 23.1 to 23.6 edits `contracts/openapi/gateway.json` or `frontend/src/lib/api-schema.d.ts`; 23.7 regenerates both
  - [x] 23.1 Organization and invites
    - Identity (`identity/org_api.py`): `GET /v1/org` (organization metadata, state, deployment type, data region, approval mode; no tenant or content data) and `PATCH /v1/org/settings` (step-up; approval mode, retention schedule, deployment type, region, SSO connection, delivery defaults; deployment type and region editable only while the organization allows it per R-12); `GET /v1/org/workspaces` and `GET /v1/org/workspaces/{id}` (metadata and state only)
    - Email-bound invites: `POST /v1/org/invites` (step-up; kinds `admin` and `successor`; `successor` bound to a frozen workspace). Migration 0029 adds the email binding to `join_codes` (keyed HMAC of the normalized email, never the plaintext) and an invite kind if the `join_codes_kind_check` lacks it; the code is shown once; `join-admin` accepts an invite only when the caller's verified email matches, with the uniform failure message otherwise and the true reason only in audit
    - Gateway `routes/org.py`, `clients/identity.py` methods, `gateway_inprocess/org.py`; matrix rows for `super_admin` with `step_up: true` on PATCH and invites
    - Frontend: an Organization settings panel (`frontend/src/components/manage/org-settings.tsx`) and an email-bound invite dialog with the copy-and-clear modal (`frontend/src/components/manage/invite-dialog.tsx`), mounted in Manage Admins; invite links carry the code in the URL fragment, the onboarding page removes the fragment from history and posts the code in the body, with `Referrer-Policy: no-referrer`
    - _Requirements: 12.1, 13.1, 16.1, 16.2, 16.8, 16.9, 18.1, 18.2, 24.1, 72.1, 81.3_
  - [x] 23.2 Co-owner management
    - Identity (`identity/co_owner_api.py`): `POST /v1/org/co-owner/invite` (step-up; email-bound invite plus a `co_owner_set` governance request; rejected when a co-owner exists), `POST /v1/org/co-owner/accept` (step-up; the invitee, through the onboarding audience; passkey registration required; starts the 72-hour cooling-off at acceptance and notifies every admin), `DELETE /v1/org/co-owner` (step-up) and `GET /v1/org/co-owner` (state only, `# not in §15`); the effect reuses `co_owner_set_effect` in `identity/lifecycle.py` and gives the co-owner the `super_admin` role
    - Migration 0030 for the co-owner invite binding if 0029's columns cannot be shared without editing 23.1's files; at most one live co-owner membership (R-1.9)
    - The 14-day "designate a co-owner" prompt for production organizations without one, surfaced as a flag in `GET /v1/me` capabilities for the Super Admin
    - Gateway `routes/co_owner.py`, `clients/identity.py` methods, `gateway_inprocess/co_owner.py`; matrix rows (`super_admin` for invite, delete and read; `authenticated` for accept), gated by `governance_requests`
    - Frontend: a co-owner card in Manage Admins (`frontend/src/components/manage/co-owner.tsx`) with invite, pending state, cooling-off countdown and removal; an accept screen under `(onboarding)`
    - _Requirements: 1.9, 9.3, 15.1, 15.2, 15.3, 15.4, 15.5, 15.6, 24.1, 72.1, 72.2, 73.1, 81.3_
  - [x] 23.3 Account: authenticators, sessions and onboarding status
    - Identity (`identity/account_api.py`): `GET /v1/me/authenticators` (count and types, no secrets) from counts the identity worker syncs read-only from the Management API (migration 0031 for the synced counts table if none exists); extend `GET /v1/me` with `auth_strength` and `has_backup_authenticator`, with capabilities limited to enrollment and status while the organization is `pending`; `GET /v1/onboarding/status` for the onboarding audience (membership and organization state, no other data)
    - Sessions: the BFF keeps a per-user index of its Valkey sessions in `frontend/src/lib/session-store.ts` (opaque ID, created, last seen, coarse user agent; no tokens); BFF route handlers under `frontend/src/app/api/account/sessions/` list them and delete one or all; "sign out everywhere" also calls a new Gateway `POST /v1/me/sessions/revoke` (`# not in §15`) that bumps `pv`, revokes Auth0 sessions through identity (`auth0_mgmt.revoke_user_sessions`) and closes open streams within the R-23 SLO; a deleted session ID is rejected on the next request
    - Gateway `routes/account.py`, the `/v1/me` change in `gateway/app.py`, `clients/identity.py` methods, `gateway_inprocess/account.py`; matrix rows (`authenticated` for `/v1/me/authenticators` and `/v1/onboarding/status`, all members for the revoke)
    - Frontend: the account page (`(account)/profile`) gets an authenticator list (`frontend/src/components/account/authenticators.tsx`), a backup authenticator prompt for privileged users with fewer than two phishing-resistant authenticators, and an active sessions list with per-session sign-out and "sign out everywhere" (`frontend/src/components/account/sessions.tsx`); the onboarding "awaiting approval" page polls `GET /v1/onboarding/status`
    - _Requirements: 10.7, 13.5, 20.2, 20.3, 20.4, 21.3, 21.4, 23, 71.1, 71.2, 81.5_
  - [x] 23.4 Workspace admin lists: walls, break-glass, emergency access, admin drawer and reason field
    - Identity (`identity/lists_api.py`, using `identity/scope_admin.py`): `GET /v1/workspace/walls` (the workspace admin's view; opaque rows for an open `wall_lift` approver), `GET /v1/workspace/break-glass` (active and recent sessions with expiry), the remaining matters routes `GET`, `PATCH`, `DELETE /v1/workspace/matters/{id}`, and `GET /v1/access/emergency` (a tenant sees their own exceptions; the admin sees the workspace's); `POST /v1/access/emergency/{id}/end` allowed to the tenant for their own exception as well as the admin
    - Admin drawer: `GET /v1/org/admins/{id}` (counts only: tenants, documents, 30-day token usage, last active; never tenant identities) with the membership status history from the lifecycle transition log (migration 0032 only if no transition log exists)
    - Reason field: `POST /v1/org/admins/{id}/{action}` and `POST /v1/workspace/tenants/{id}/{action}` (and the two `DELETE`s) accept a `reason_code` from a fixed list plus an optional note; the code goes to audit metadata and the note only to the sealed payload; edit the existing routes in `gateway/app.py`
    - Gateway `routes/lists.py`, `clients/identity.py` methods, `gateway_inprocess/lists.py`; matrix rows gated by `matters_walls_tiers` (walls, break-glass, matters, emergency) and ungated for the drawer
    - Frontend: walls list with the lift workflow on `(workspace-admin)/walls` (`frontend/src/components/manage/walls.tsx`), break-glass session list in `frontend/src/components/manage/break-glass.tsx`, an emergency-access panel for tenants in medical workspaces (reason code from the fixed list, note, 60-minute countdown, end) in `frontend/src/components/chat/emergency-access.tsx`, the admin drawer (`frontend/src/components/manage/admin-drawer.tsx`) and a reason dialog (`frontend/src/components/manage/reason-dialog.tsx`) used by the row actions in `manage-admins.tsx` and `manage-tenants.tsx`
    - _Requirements: 6.1, 6.7, 6.9, 7.1, 7.2, 7.3, 7.8, 8.3, 8.4, 60.5, 72.1, 74.1, 75.2, 80.5, 81.3, 81.4_
  - [x] 23.5 Documents: OCR review, held documents and tier and matter controls
    - Ingestion: `POST /v1/documents/{id}/ocr-review` (owner or admin; submits corrected text for quarantined pages and creates a new document version with `text_source = human_corrected` and offsets preserved, through `pipeline.accept_ocr_review`), plus `GET /v1/documents/{id}/pages/{n}` (`# not in §15`; page image from the object store and the extracted text of a quarantined page, owner or admin only); migration 0033 for any version or page columns that are missing
    - `PATCH /v1/documents/{id}` (owner; title, matter, visibility and `confidentiality_tier` within the uploader's tier ceiling; writes the `index_outbox` row in the same transaction) and `GET /v1/documents/{id}/download` (presigned GET, visibility re-checked under RLS)
    - Held documents: `GET /v1/workspace/held-documents` (metadata only: ID, size, date, matter label; no title or text), `POST /v1/workspace/held-documents/{id}/reassign` (to another tenant on the same matter, without opening the document) and `DELETE /v1/workspace/held-documents/{id}` (step-up; key destroyed)
    - Gateway `routes/documents.py`, `clients/documents.py` methods, `gateway_inprocess/documents_extra.py`; matrix rows (`admin` and `tenant` for the document routes, `admin` with `step_up: true` on the held-document delete), OCR routes gated by `malware_scan_ocr`
    - Frontend: an OCR review screen with the page image beside a text editor (`frontend/src/components/library/ocr-review.tsx`), tier and matter controls on each document row (`frontend/src/components/library/document-controls.tsx`), both mounted in `library.tsx`; the holding queue in Manage Tenants (`frontend/src/components/manage/holding-queue.tsx`)
    - _Requirements: 5.1, 5.3, 17.5, 17.6, 17.7, 36.1, 42.3, 42.4, 43.2, 74.1, 75.1, 81.2, 81.4_
  - [x] 23.6 Remaining §15: quotas, workspace policy, operator access approvals, citations, exports and retrieval preview
    - Quotas: `PUT /v1/org/admins/{id}/quotas` (step-up; workspace and tenant limits rejected above the organization ceiling) and `GET /v1/org/quotas` (`# not in §15`; organization ceiling and per-workspace usage), in `identity/quotas_api.py`
    - Workspace policy: `GET` and `PATCH /v1/workspace/policy` (step-up on PATCH; join policy for the Admin Code with allowed email domains, `emergency_access` for medical workspaces; `admin_can_read_private` stays governed by the `private_read_enable` request) in `identity/policy_api.py`
    - Operator access approvals (customer side): `GET /v1/workspace/operator-access-requests` and `POST .../{id}/approve` (step-up), `/deny`, `/revoke` for content access, plus `GET` and approve, deny, revoke for control-plane metadata access under `/v1/org/operator-access-requests` (`# not in §15`) for the Super Admin; the ops service (`ops/jit.py`) records the decision and writes the grant to the customer's audit view; new client `clients/ops.py`; gated by `operator_plane`
    - Citations: `GET /v1/citations/{request_id}/{alias}` resolving the request-local alias through the ledger to title, version, page range, section or clause and highlighted span, with visibility re-checked under RLS; new client `clients/retrieval.py`
    - Exports: `POST /v1/exports` (step-up; the caller's own audit history and answers as a background job whose result is a presigned download; never another user's data) and `GET /v1/exports/{id}` (`# not in §15`) in the audit service
    - Retrieval preview: `POST /v1/workspace/tenants/{user_id}/grants/preview` (`# not in §15`; for proposed grants, the count and metadata of matter documents the tenant could retrieve under rules 1 to 8, walls and tier ceilings applied, no private documents and no chunk text) in the retrieval service; gated by `matters_walls_tiers`
    - Gateway `routes/remaining.py`, `gateway_inprocess/remaining.py`; matrix rows per route
    - Frontend: quota editor in the admin drawer area (`frontend/src/components/manage/admin-quotas.tsx`), workspace policy tab and the join-policy selector in the Admin Code panel (`frontend/src/components/manage/workspace-policy.tsx`, small edit in `code-panel.tsx`), operator approvals (`frontend/src/components/manage/operator-approvals.tsx`), the citation side panel calling the citations route (`frontend/src/components/chat/citation-panel.tsx`), an export button on `(app)/audit`, and the grants preview in the grants editor (`frontend/src/components/manage/grants-preview.tsx`)
    - _Requirements: 4.1, 5.2, 6.2, 6.5, 7.1, 17.9, 24.1, 43.3, 43.4, 56.2, 62.4, 64.1, 64.2, 67.2, 67.3, 67.5, 67.6, 72.1, 74.1, 75.1, 81.1, 81.4_
  - [x] 23.7 Integration: contracts, generated types and build
    - Fix the Alembic `down_revision` chain over 0029 to 0034 and run `make migrate`; resolve any merge overlap in the shared files (`production.py`, `gateway/app.py`, `identity/api.py`, `gateway_inprocess/production.py`, `clients/identity.py`, `authz-matrix.yaml`, `manage-admins.tsx`, `manage-tenants.tsx`, `library.tsx`)
    - Regenerate `contracts/openapi/gateway.json` with `tools/export_openapi.py` and `frontend/src/lib/api-schema.d.ts` with `pnpm --dir frontend gen:api`; replace any hand-written request types in the new components with the generated ones
    - Run `make lint` (ruff, import contracts, tsc), `pnpm --dir frontend typecheck` and `pnpm --dir frontend build`, and `make test` so existing tests still pass; no new eslint errors beyond the 39 that already exist
    - Smoke: start the app with `make start >> data/e2e/app.log 2>&1` in the background, confirm the Gateway's matrix and OpenAPI drift check passes at start and `curl -s http://127.0.0.1:8000/v1/health` reports healthy, and open each new screen on `http://localhost:3000` once per role; localhost only, no password retries
    - _Requirements: 2.3, 70.4, 80.1, 81_
    - Unverified: see reports/task-23.7.md ## Discrepancy / limits (verification steps not evidenced in the repo)
  - [ ]* 23.8 Write integration tests for the task 23 routes
    - Each new route answers 404 identical to missing for every unlisted role, a disabled flag and an out-of-scope ID; step-up routes return the RFC 9470 challenge without fresh authentication; invites reject a mismatched email with the uniform message; held documents expose no title or text; citations re-check visibility after a grant is removed; the grants preview is a subset of the access oracle for the proposed grants
    - _Requirements: 2.2, 2.6, 2.7, 16.8, 17.6, 24.1, 43.4, 70.1, 81.4_

- [~] 22. Final checkpoint - Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Follow the "Execution order" in the Overview, not document order: task 0 first, then the remaining code tasks, then the mandatory tests 3.10, 5.5 and 15.8, then optional tests if budget allows.
- Tasks marked with `*` are optional and can be skipped; the gates for a stage may still require some of them when stage closes resume.
- Tasks marked `(deferred)` are not required work now (CI/CD, attestations, stage closes). They stay in the dependency graph after all other work so their IDs remain traceable.
- Verbose errors (task 0) never show secrets, tokens, cookies, join codes, passwords or document, question or answer text, and never change the 404-equals-missing or uniform join-code failure behavior.
- All 40 design properties have a property test sub-task; Property 31 has a second sub-task (9.2) for the object case.
- DEV-15 is closed in Stage 1 with the access rules; the design's stage table does not list it.
- DEV-21 stays open until Q-04 is answered (task 3.6 only freezes the features).
- R-65 (compliance mapping for counsel review) and the external validation and counsel sign-off in Stages 10 and 11 are not coding work and have no task.
- Tasks that say "pending Q-xx" build the v3.1 default; an answer that differs changes that task before it starts.
- Task 23 closes the §15 gaps listed in R-71 to R-75 and R-81 that no earlier task covered. Its sub-tasks 23.1 to 23.6 own separate new modules, migration numbers (0029 to 0034) and matrix blocks so they can run in parallel; the shared files they touch with one-line edits are listed in 23.7, which merges them and regenerates `contracts/openapi/gateway.json` and the frontend types. The meaning of `POST /v1/exports` (own audit history and answers) is an assumption: requirements.md names the route without its content.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["0.1"] },
    { "id": 1, "tasks": ["0.2", "0.3"] },
    { "id": 2, "tasks": ["0.4"] },
    { "id": 3, "tasks": ["2"] },
    { "id": 4, "tasks": ["4"] },
    { "id": 5, "tasks": ["6"] },
    { "id": 6, "tasks": ["7.1"] },
    { "id": 7, "tasks": ["7.6"] },
    { "id": 8, "tasks": ["7.2", "7.8"] },
    { "id": 9, "tasks": ["7.13"] },
    { "id": 10, "tasks": ["8"] },
    { "id": 11, "tasks": ["10"] },
    { "id": 12, "tasks": ["12"] },
    { "id": 13, "tasks": ["14"] },
    { "id": 14, "tasks": ["15.10"] },
    { "id": 15, "tasks": ["16"] },
    { "id": 16, "tasks": ["17.2"] },
    { "id": 17, "tasks": ["18"] },
    { "id": 18, "tasks": ["19.1", "19.4", "19.5"] },
    { "id": 19, "tasks": ["19.3", "19.8"] },
    { "id": 20, "tasks": ["19.7"] },
    { "id": 21, "tasks": ["20"] },
    { "id": 22, "tasks": ["21.5"] },
    { "id": 23, "tasks": ["23.1", "23.2", "23.3", "23.4", "23.5", "23.6"] },
    { "id": 24, "tasks": ["23.7"] },
    { "id": 25, "tasks": ["3.10", "5.5", "15.8"] },
    { "id": 26, "tasks": ["0.5", "3.11", "3.12", "3.13", "3.14", "3.15", "3.16", "3.17", "3.18", "3.19", "5.4", "5.7", "5.8", "5.9", "5.12", "5.14", "7.4", "7.7", "7.9", "7.11", "7.12", "9.5", "9.9", "9.11", "9.12", "9.13", "11.2", "11.4", "11.5", "13.2", "13.4", "13.6", "13.8", "15.2", "15.3", "15.4", "15.5", "15.9", "15.11", "19.2", "19.6", "23.8"] },
    { "id": 27, "tasks": ["9.2", "5.16", "7.14", "13.10", "15.12", "17.4", "19.9", "21.1", "21.2", "21.3", "21.4"] },
    { "id": 28, "tasks": ["1.10"] },
    { "id": 29, "tasks": ["1.11"] },
    { "id": 30, "tasks": ["3.20"] },
    { "id": 31, "tasks": ["5.17"] },
    { "id": 32, "tasks": ["7.15"] },
    { "id": 33, "tasks": ["9.14"] },
    { "id": 34, "tasks": ["11.6"] },
    { "id": 35, "tasks": ["13.11"] },
    { "id": 36, "tasks": ["15.13"] },
    { "id": 37, "tasks": ["17.5"] },
    { "id": 38, "tasks": ["19.10"] },
    { "id": 39, "tasks": ["21.6"] },
    { "id": 40, "tasks": ["22"] }
  ]
}
```
