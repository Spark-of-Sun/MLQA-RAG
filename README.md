# Cyte: verified question answering over legal and medical documents

Cyte answers questions from a team's own legal and medical documents, and every sentence of an answer must quote the
page and clause it comes from. A sentence that its cited passage does not support is removed before anyone sees it.
When the documents do not answer the question, Cyte says so instead of guessing.

Cyte is made by Onekami and runs at https://onekami.site. This repository (`legal-medical-qa`) holds the whole
system: the API and its services, the database schema and policies, the website and product screens, the test corpus
and the evaluation harness.

- **Run it on your own computer:** [local-deploy.md](local-deploy.md)
- **How customers use it:** [docs/user-guide.md](docs/user-guide.md)

## What it does

- **Organizations and workspaces.** An organization (a law firm, a hospital) has workspaces, for example one per
  practice group or department. Three roles: the **Super Admin** owns the organization and manages admins, an
  **Admin** runs one workspace, and a **Member** works inside it.
- **Joining by code.** People join with one-time invite codes and are approved by the role above them. Every role and
  status lives in the database; nothing is trusted from the sign-in token.
- **Private by default.** A member's uploads are private. Who can read a document is decided in one place, inside
  PostgreSQL. The Super Admin has no path to documents or questions at all.
- **Cited answers.** Questions are answered only from passages the asker is allowed to read. Each sentence carries
  citations that open the exact highlighted passage, with the checks it passed.
- **Audit.** Every action is written to an append-only, hash-chained audit trail that any role can verify.

## How an answer is made

1. **Ingestion.** PDF, DOCX, HTML, XML (JATS, drug labels, eCFR) and text files are parsed into structure-aware
   passages (sections, clauses, tables) with page numbers, then embedded for search.
2. **Retrieval.** Hybrid search over meaning, wording and exact identifiers (section numbers, drug names), fused and
   re-ranked by a cross-encoder. Only passages the asker may read are candidates, enforced by row-level security.
   The chosen passages are written to a **retrieval ledger** with their hashes and ranks.
3. **Generation.** A language model drafts the answer from the ledger passages only, under short request-local
   aliases, with a versioned prompt whose hash is recorded.
4. **Validation.** A deterministic citation validator checks every sentence:

   | Check | Rule |
   | --- | --- |
   | V1 | Citation format is valid |
   | V2 | The cited source was retrieved for this question |
   | V3 | The source has not changed since retrieval |
   | V4 | The sentence is cited |
   | V5 | Numbers and dates match the source |
   | V6 | The source entails the claim |
   | V7 | A refusal uses the canonical wording |
   | V8 | The citation resolves to a page and section |

5. **Release.** Only sentences that pass are released, after the audit event is committed. A removed sentence
   leaves a visible marker. If nothing passes, the answer is a refusal.

## Architecture

The design is the Cyte master system design (v3.1), summarized in
[.kiro/specs/legal-medical-qa/design.md](.kiro/specs/legal-medical-qa/design.md) with its requirements in
[requirements.md](.kiro/specs/legal-medical-qa/requirements.md). Its core rule: **Auth0 authenticates, PostgreSQL
authorizes** ([ADR 0003](docs/adr/0003-auth0-authenticates-postgres-authorizes.md)).

```mermaid
flowchart LR
  B[Browser] -- session cookie --> FE[frontend :3000<br/>Next.js BFF]
  FE -- Auth0 access token --> GW[gateway :8000]
  GW -- context token --> ID[identity :8005]
  GW -- context token --> ING[ingestion :8001]
  GW -- context token --> RET[retrieval :8002]
  GW -- context token --> GEN[generation :8003]
  GW -- context token --> VAL[citation_validator :8004]
  GW -- context token --> AUD[audit :8007]
  OPS[ops :8006<br/>separate ingress] --> ID
  subgraph Stores
    PG[(PostgreSQL 18<br/>FORCE RLS)]
    QD[(Qdrant)]
    VK[(Valkey)]
    S3[(SeaweedFS / S3)]
    KMS[(OpenBao / AWS KMS)]
  end
  GW & ID & ING & RET & GEN & VAL & AUD --> PG
  ING & RET --> QD
  ING --> S3
  ID & ING & RET & GEN & AUD --> KMS
  GW & FE --> VK
```

| Component | Responsibility |
| --- | --- |
| **frontend** | Next.js 16 website and product screens. The BFF is the only holder of tokens; the browser gets an opaque session cookie. Strict nonce-based CSP |
| **gateway** | The only public API. Checks every route against `contracts/authz-matrix.yaml` (a role not listed gets 404, so a route's existence is not revealed), orchestrates the query flow and releases validated sentences |
| **identity** | Organizations, workspaces, memberships, join codes, approvals and state machines (control plane: no access to documents) |
| **ingestion** | Upload, scanning, parsing, chunking and indexing, with an outbox and reconciler for the vector index |
| **retrieval** | Hybrid search and re-ranking under the asker's scope; sole writer of the retrieval ledger |
| **generation** | Prompting and the language model call, with per-organization provider, budget and token limits |
| **citation_validator** | Checks V1 to V8 on every sentence; no generative model |
| **audit** | Hash-chained audit events, sealed payloads, anchoring and retention |
| **ops** | Operator plane with just-in-time access, on its own ingress and identity provider |

**Planes.** The data plane (ingestion, retrieval, generation, validator, audit reader) handles content. The control
plane (identity) has no database grant on documents, passages, the ledger or audit payloads. The operations plane is
separate again.

**Security model.**

- **Authorization in the database.** Every table has FORCE row-level security. Each service connects with its own
  role, which owns nothing and cannot bypass RLS; services refuse to start if any role could. Context is set per
  transaction, so a pooled connection never carries one person's scope into the next request.
- **One access decision.** The rule is written once in SQL, mirrored by the vector-store filter and checked against
  an independent Python oracle in tests.
- **Encryption.** Contact details, document titles, passages, questions and answers are encrypted per column with
  AES-256-GCM, under per-organization keys held in OpenBao locally or AWS KMS. Each ciphertext is bound to its row and
  scope, so a copied value does not decrypt elsewhere.
- **Audit.** There is one hash chain per workspace plus a control chain per organization, in monthly partitions. A
  trigger blocks UPDATE and DELETE, and anyone can verify the chain.
- **Contracts as source of truth.** The authorization matrix, OpenAPI document, state machines and feature flags
  live in `contracts/`. Code and tests are checked against them, and the gateway refuses to start on drift.

Decisions are recorded in [docs/adr/](docs/adr/): service split, tenancy, vector isolation, key hierarchy, delivery
and validator, context tokens, audit sealing, object store, queue and toolchain.

## Implementation status

The design is built stage by stage (`stages.toml`, `make gate`). Each production capability sits behind a flag in
`contracts/features.toml` and stays off until the gates bound to it pass.

| Area | Running today | Written, switched off by flag |
| --- | --- | --- |
| Deployment | Service packages run inside one gateway process | Separate deployables with context tokens (`context_tokens`) |
| Authorization | FORCE RLS, per-service NOBYPASSRLS roles, 404 for unlisted routes | Matters, tiers and ethical walls (`matters_walls_tiers`), two-person governance (`governance_requests`) |
| Sign-in | Auth0 Universal Login, roles from PostgreSQL | Auth0 Organizations, passkeys and step-up (`auth0_organizations`), server-side sessions (`server_side_sessions`) |
| Search | pgvector and PostgreSQL full text, local ONNX re-ranker | Qdrant behind `lmqa_vectorstore` (`qdrant_vectors`), self-hosted embeddings (`self_hosted_models`) |
| Validation | V1 to V8, with V6 by a model entailment pass that can only remove sentences | Pinned NLI model for V6 (`pinned_nli_validator`) |
| Delivery | Whole answer validated, then returned | Sentence-by-sentence streaming with signed verdicts (`sentence_streaming`) |
| Keys | Column encryption under per-organization keys in OpenBao | KeyGuard and crypto-shredding (`envelope_encryption`) |
| Files | Originals on local disk | Encrypted S3 object store (`object_store`), ClamAV and OCR (`malware_scan_ocr`) |
| Audit | Per-workspace chains, monthly partitions, verification | Hourly anchoring to an Object Lock bucket (needs AWS), operator plane (`operator_plane`) |

The open deviations from the design are listed in [docs/mvp.md](docs/mvp.md), and the status of each stage in
[docs/production.md](docs/production.md).

## Repository layout

```
contracts/      authz-matrix.yaml, openapi/, state-machines.yaml, features.toml, claims/, schemas/
db/             migrations/ (schema, applied by Alembic), policies/ (RLS, helpers, audit chain), roles/ (grants)
libs/           lmqa_models   settings, contracts, errors, principals
                lmqa_db       per-service pools, scoped transactions, migrations
                lmqa_auth     Auth0 token verification, context tokens
                lmqa_keys     key providers (OpenBao, AWS KMS), column encryption, key ring
                lmqa_audit    audit append and sealing
                lmqa_security redaction, join codes, sealing
                lmqa_vectorstore, lmqa_objectstore, lmqa_testing (access oracle, strategies)
services/       gateway  identity  ingestion  retrieval  generation  citation_validator  audit  ops
frontend/       Next.js 16: src/app/(site) website, (onboarding|app|account|super-admin|workspace-admin) product
                screens, api/backend (BFF), api/contact (contact form)
prompts/        templates/, few_shot_examples/, registry.toml (hashed into every answer's audit record)
corpus/         manifest.toml (URL, licence, SHA-256) and fetchers.py; data/ is fetched, not committed
eval/           retrieval and answer evaluation against eval/floors.toml
infra/          Dockerfiles, compose configuration, Auth0 (OpenTofu), AWS, KeyGuard
tests/          contract/, integration/, controls/ (planted-fault negative controls)
tools/          doctor, gen_env, db_migrate, gatekeeper, load_corpus, demo, auth_harness, export_openapi
docs/           deploy.md (onekami.site), user-guide.md, adr/, runbooks/, versions.md
```

## Documentation

| Document | Contents |
| --- | --- |
| [local-deploy.md](local-deploy.md) | Run Cyte on your own computer |
| [docs/deploy.md](docs/deploy.md) | Deploy to a server behind Cloudflare (how onekami.site runs) |
| [docs/user-guide.md](docs/user-guide.md) | The customer guide |
| [.kiro/specs/legal-medical-qa/](.kiro/specs/legal-medical-qa/) | Design, requirements and task plan |
| [docs/adr/](docs/adr/) | Architecture decision records |
| [docs/runbooks/](docs/runbooks/) | Operational runbooks (key rotation, restore, stuck ingestion and more) |
| [docs/versions.md](docs/versions.md) | Pinned versions of every tool and dependency |

## Licence

Copyright 2026 Ganpati Kumar Sah. This code is source-available under the
[PolyForm Noncommercial License 1.0.0](LICENSE.md): you may use, study and change it for personal and other
noncommercial purposes (including use by charities, schools, public research bodies and government institutions).
**Commercial use is not permitted** without a separate licence; write to contact@onekami.site.

If you share the code, include `LICENSE.md` and the `Required Notice:` line in `NOTICE`. Third-party packages keep
their own licences, and the documents under `corpus/` keep the licences listed in `corpus/manifest.toml`.
