# Game Agent - Threat Model

This document provides a threat model for Game Agent following the STRIDE
methodology.

Game Agent has two clearly separated scopes, and this document keeps them
separate:

1. **The deployed read-only chat path.** This is the current product behavior.
   It authenticates users, answers questions, and calls AWS provider APIs
   **read-only**. It is analyzed in [Part I](#part-i-deployed-read-only-chat-path).
2. **The optional operations control plane (planned).** This is an *optional*,
   **default-disabled** deployment that adds operations APIs, direct
   authenticated approval, prepared executors, remote MCP access, and narrowly
   bounded autonomy. **None of its infrastructure, permissions, executors, or
   write credentials are created by the default deployment.** Its boundaries are
   fixed by accepted Architecture Decision Records (ADRs) and versioned
   contracts and are analyzed in
   [Part II](#part-ii-optional-operations-control-plane-planned).

> **Reading rule (do not skip).** A control described in Part II is a **planned
> or default-disabled** requirement on future implementation unless it is
> explicitly labelled **Deployed today**. Do not rely on a Part II control as if
> it already runs. Read-only IAM in the deployed path is **not** future write
> authorization. Model output, an operation identifier, and an automation
> identity are **never** authorization. Source-control provider writes always
> require human approval.

## Document Information

- **Version**: 2.3
- **Last Updated**: 2026-12-10
- **Status**: Approved for the deployed chat path; planned-control analysis for
  the optional operations control plane
- **Author**: Security Engineering
- **Methodology**: STRIDE per element, with attack trees for the highest-risk
  flows
- **Authoritative sources**: This model is derived from and must stay
  consistent with the accepted ADRs
  ([0001](adr/0001-preserve-chat-and-add-optional-operations.md),
  [0002](adr/0002-use-protocol-neutral-operations-services.md),
  [0003](adr/0003-isolate-provider-writes.md),
  [0005](adr/0005-persist-operations-and-recover-workflows.md)), the proposed
  [ADR 0004](adr/0004-expose-governed-public-mcp-facade.md), the proposed
  [ADR 0008](adr/0008-hand-off-chat-proposals-to-direct-approval.md), the versioned
  [Operations Contracts](OPERATIONS_CONTRACTS.md), and
  [Identity and Authorization](IDENTITY_AND_AUTHORIZATION.md). If this document
  and those sources disagree, those sources win and this document is the defect.

## How to Read the Status Column

Every threat row and attack-tree leaf carries an explicit status so that a
reviewer never confuses an aspiration with a running control:

| Status | Meaning |
|---|---|
| **Deployed** | The control runs in the current default deployment. |
| **Deployed (app-layer)** | The control runs today in application/adapter code that is present in the repository but only exercised when operations are enabled. |
| **Planned** | The control is a mandatory requirement on a future phase. It is **not** deployed. It is owned by the phase named in the row. |
| **Default-disabled** | The capability exists in design/code but is off unless an owner explicitly enables it; the safe (denying) behavior is the default. |
| **Residual** | A risk that remains after the named controls and requires a compensating control, a live exercise, or explicit acceptance. |

---

# Part I: Deployed Read-Only Chat Path

## System Overview

### Purpose

Game Agent is an AI-powered conversational assistant for managing AWS game
server infrastructure, specifically Amazon GameLift and Amazon EKS resources,
with cost analysis. The deployed path is **read-only**: it never mutates a
provider resource.

### Architecture Diagram

```
+----------------+     +------------------+     +-------------------+
|    End User    |---->|  ECS Express     |---->|  Bedrock AgentCore|
| (Web Browser)  |     | (Next.js Frontend)|     |  (AI Backend)    |
+----------------+     +------------------+     +-------------------+
        |                      |                        |
        v                      v                        v
+----------------+     +------------------+     +-------------------+
| Amazon Cognito |     | CloudWatch Logs  |     |  MCP Servers     |
| (Auth)         |     | (Observability)  |     |  (AWS Integration)|
+----------------+     +------------------+     +-------------------+
                                                       |
                                         +-------------+-------------+
                                         |             |             |
                                         v             v             v
                                    +--------+   +--------+   +--------+
                                    |GameLift|   |  EKS   |   | Cost   |
                                    | API    |   |  API   |   |Explorer|
                                    | (RO)   |   | (RO)   |   | (RO)   |
                                    +--------+   +--------+   +--------+
```

### Data Flow

1. User authenticates via Cognito.
2. User sends a query through the Next.js frontend.
3. Frontend calls the Bedrock AgentCore Runtime using SigV4.
4. AgentCore invokes the Orchestrator.
5. Orchestrator routes to specialist agents.
6. Specialists query AWS APIs via MCP servers using **read-only** IAM.
7. Response flows back through the chain.

## Trust Boundaries (Deployed)

These four boundaries and their authentication mechanisms are described in
detail in [`SECURITY.md`](../SECURITY.md#trust-boundaries--data-flow).

### Boundary 1: Internet to Application

- **Entry Points**: ECS Express ALB HTTPS endpoint
- **Exit Points**: API responses
- **Trust Level**: Untrusted

### Boundary 2: Frontend to Backend

- **Entry Points**: AgentCore Runtime API (SigV4)
- **Exit Points**: Agent responses
- **Trust Level**: Authenticated users

### Boundary 3: Application to AWS Services

- **Entry Points**: MCP server calls under a **read-only** IAM role
- **Exit Points**: AWS API responses
- **Trust Level**: IAM-controlled, read-only

### Boundary 4: Prompts to Model

- **Entry Points**: Bedrock model invocation
- **Exit Points**: Model output (treated as untrusted proposal data)
- **Trust Level**: Untrusted content in, untrusted content out

## STRIDE Analysis (Deployed)

### Spoofing

| Threat ID | Threat | Component | Mitigation | Status |
|-----------|--------|-----------|------------|--------|
| S1 | Unauthorized access via stolen credentials | Cognito Auth | MFA recommended, password policy enforced | Deployed |
| S2 | JWT token theft | Frontend/Backend | HttpOnly cookies, short token lifetime | Deployed |
| S3 | Session hijacking | User sessions | Secure cookie flags, session validation | Deployed |
| S4 | API key exposure | MCP Servers | IAM roles (no static keys) | Deployed |

### Tampering

| Threat ID | Threat | Component | Mitigation | Status |
|-----------|--------|-----------|------------|--------|
| T1 | Prompt injection to modify agent behavior | AI Backend | Guardrails, input validation, topic constraints on the latest user message (scope topics are detect-only on output); model output treated as untrusted | Deployed |
| T2 | Request tampering | API Layer | HTTPS, SigV4 signature covers URL/headers/body, request validation | Deployed |
| T3 | Log tampering | CloudWatch | CloudWatch access controls; see ledger append-only note in Part II | Deployed |
| T4 | Configuration tampering | Infrastructure | CloudFormation managed, Git version control | Deployed |

### Repudiation

| Threat ID | Threat | Component | Mitigation | Status |
|-----------|--------|-----------|------------|--------|
| R1 | Denial of malicious queries | User actions | CloudWatch logging, audit trail | Deployed |
| R2 | Admin action denial | Administrative ops | CloudTrail logging | Deployed |
| R3 | AWS API call denial | MCP operations | CloudTrail, X-Ray tracing | Deployed |

### Information Disclosure

| Threat ID | Threat | Component | Mitigation | Status |
|-----------|--------|-----------|------------|--------|
| I1 | Sensitive data in AI responses | AI Backend | Bedrock Guardrails PII filters | Deployed |
| I2 | AWS credentials exposure | MCP Servers | IAM roles, no static credentials | Deployed |
| I3 | Log data leakage | CloudWatch | `sanitize_log_data()`, access control, no raw tokens/PII | Deployed |
| I4 | Conversation history exposure | Memory System | User-scoped sessions keyed by a pseudonymous `actor_id` (a digest of the verified subject), encryption at rest | Deployed |
| I5 | Internal infrastructure details | AI Responses | Guardrails regex filters | Deployed |
| I6 | Customer data cross-contamination | Multi-tenant | User-scoped sessions, separate contexts | Deployed |
| I7 | Prompt/response content in exported traces | Observability | Startup redaction guard: GenAI content capture off, span attributes redacted, agent-span system prompt dropped or redacted (by Strands version) and error-path text dropped, and MCP tool-content instrumentation suppressed by default; opt-in fails closed. Fail-open on a skipped guard path: a missing or renamed internal leaves that content exportable until fixed, surfaced by one content-free WARNING per path and an incomplete-redaction startup posture line, with the signature-pin and direct-import tests as the CI drift guard. AWS SDK error messages and stack traces are scrubbed at the span-exporter boundary in the runtime and the MCP subprocesses, which fail closed and export no spans if the scrubber cannot be installed (#578). Service-produced memory spans stay open; both are documented in SECURITY.md. | Residual |

### Denial of Service

| Threat ID | Threat | Component | Mitigation | Status |
|-----------|--------|-----------|------------|--------|
| D1 | API flooding | ECS Express | Auto-scaling, WAF rate limiting | Partial |
| D2 | Large prompt attacks | AI Backend | Input length limits (32KB) | Deployed |
| D3 | Resource exhaustion | MCP Servers | Connection pooling, timeouts | Deployed |
| D4 | Cost exhaustion | AI Backend | Bedrock quotas, monitoring | Partial |

### Elevation of Privilege

| Threat ID | Threat | Component | Mitigation | Status |
|-----------|--------|-----------|------------|--------|
| EoP1 | User to Admin escalation | Cognito | Group-based authorization, admin-only user creation | Deployed |
| EoP2 | Read to Write escalation | AWS APIs | **Read-only IAM policies** — the deployed role has no provider write, and read-only IAM is **not** a latent write grant | Deployed |
| EoP3 | Cross-tenant access | Multi-tenant | User-scoped sessions, IAM conditions | Deployed |
| EoP4 | Agent tool abuse | AI Backend | Tool allowlists, limited read-only capabilities | Deployed |

> **Note on EoP2.** The deployed AgentCore execution role grants only
> `Describe`/`Get`/`List` provider reads (GameLift, EKS, EC2, Auto Scaling,
> Cost Explorer, Cost Optimization Hub, Compute Optimizer, CloudWatch
> `GetMetricData`) plus scoped memory access and read/write to the product's
> *own* cost-snapshot DynamoDB table and log groups. The memory grant creates,
> reads, lists, and prunes session **events** (the session manager deletes an
> event only when it replaces a message or migrates a legacy event, and only
> within this project's own `gameagent*` memory) and creates/retrieves LTM
> **records**; it cannot create or destroy a memory resource and cannot delete a
> memory record. After #482 it attaches **no** AWS
> managed read policies and no account-wide CloudFormation, CloudControl, or
> log-content reads. It grants **no** GameLift/EKS mutation, no `iam:PassRole`,
> no Step Functions, and no executor role. Provider writes are introduced only
> by the optional control plane in Part II, behind a **separate** role. This
> applies the Amazon *Least Privilege Design* best practice (start from zero
> permissions and add only what a component needs) and *Prevent Privilege
> Escalation* (no mutating IAM actions, `PassRole` scoped and conditional).

---

# Part II: Optional Operations Control Plane (Planned)

> **Status banner.** Everything in Part II is **optional and default-disabled**.
> Per [ADR 0001](adr/0001-preserve-chat-and-add-optional-operations.md) the
> single backend-enforced deployment ceiling
> `GBAW_OPERATIONS_MODE=disabled|observe|advise|remediate|operate` defaults to
> `disabled`; the default deployment **creates no operations resources and adds
> no operations cost**. The first write capability requires its own
> implementation and security review before any executor role is deployed
> ([ADR 0003](adr/0003-isolate-provider-writes.md)). Token-audience separation
> (OP-H7, [ADR 0008](adr/0008-hand-off-chat-proposals-to-direct-approval.md)
> decision 1) is a precondition for enabling **any** write-adjacent or control
> route — prepare, approve, reject, dispatch, or the control plane — not only
> the chat proposal handoff.

## Phase Model

| Phase | Deployment mode | Adds | Provider writes? | Status |
|---|---|---|---|---|
| E0 | (spike) | Latency-validation harness; no infrastructure, no permissions | No | Accepted spike; nothing deployed |
| E1 | `observe` | Bounded read-only observation with durable status + append-only ledger | No | Planned |
| E2 | `advise` | Recommendations from observed state; still no write | No | Planned |
| E3 | `remediate` | Prepared operations, direct approval, prepared executor for a narrow capability | Yes, **human-approved**, per-capability role | Planned |
| E4 | `operate` (bounded) | Narrowly bounded autonomy within hard limits, emergency disablement | Yes, within calculated authority + limits | Planned |
| E5 | remote access | Optional governed public MCP facade (proposed [ADR 0004](adr/0004-expose-governed-public-mcp-facade.md)) | No (read-only first release) | Proposed |

Effective authority is the deterministic minimum of deployment mode, tenant
policy, workspace policy, principal authority, capability maximum, and operation
risk policy ([ADR 0001](adr/0001-preserve-chat-and-add-optional-operations.md)).
A UI, a model, or a request body can never raise it. Independently of
effective authority, token-audience separation (OP-H7) must land before any
phase that enables a write-adjacent or control route (prepare, approve, and
reject under #414, dispatch under #415, and control under #416) is activated, so
a chat-forwarded token cannot reach it.

## Operations Trust Boundaries (Planned)

| # | Boundary | From → To | Trusted authentication | Key rule |
|---|---|---|---|---|
| O1 | Remote client → operations edge | External MCP/OAuth/OIDC or SigV4 client → AgentCore Gateway / Operations HTTP API | Verified OAuth2/OIDC JWT (issuer, signature, expiry, token use, audience, client, scopes, tenant/workspace claims) or a separate SigV4 service principal | Principal is built only from verified auth; **never** from tool arguments, headers, or body ([ADR 0004](adr/0004-expose-governed-public-mcp-facade.md), [Identity](IDENTITY_AND_AUTHORIZATION.md)) |
| O2 | Adapter → application services | Any adapter (HTTP, MCP, chat, event) → protocol-neutral services | Adapter constructs immutable `VerifiedPrincipal`; rejects body-supplied identity | One authorization decision service for all adapters; same principal + request ⇒ same decision ([ADR 0002](adr/0002-use-protocol-neutral-operations-services.md)) |
| O3 | Approval boundary | Direct authenticated UI/API approval action → `ApprovalService` | Fresh `VerifiedPrincipal` supplied out-of-band; untrusted payload is *only* an operation id | Approval binds to stored `operation_id` + `prepared_operation_hash`, expires, and is not reachable from chat/model ([Identity](IDENTITY_AND_AUTHORIZATION.md), [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md)) |
| O4 | Durable workflow → executor | Step Functions workflow → prepared executor | Authenticated service identity distinct from requester/approver | Workflow sends **only** an operation id; identifier is not a credential; executor re-verifies everything ([ADR 0003](adr/0003-isolate-provider-writes.md), [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md)) |
| O5 | Executor → provider | Prepared executor → one allowlisted provider action | Narrow per-capability IAM role | No shell, no arbitrary code, no generic AWS/K8s calls; parameter bounds, preconditions, idempotency enforced ([ADR 0003](adr/0003-isolate-provider-writes.md)) |
| O6 | Executor → source-control provider | Source-control executor → repository | **Separate write credential**, distinct from the read credential | All writes human-approved; deterministic proposal branch; provider-enforced uniqueness ([ADR 0005](adr/0005-persist-operations-and-recover-workflows.md), [Contracts](OPERATIONS_CONTRACTS.md)) |
| O7 | Autonomy engine → operations services | Trusted autonomy code → prepare/approve/execute path | Runs as trusted code, re-observes current state | Selects an exact registered capability/playbook/executor; hard risk/rate/cost/concurrency/frequency/cooldown/blast-radius limits; fail-closed escalation |
| O8 | Persistence & audit | Application services → DynamoDB + object storage + ledger | Fenced conditional/transactional writes | Append-only ledger by mandatory conditional `PutItem`; hash-verified externalized content; single-flight lease with fencing ([ADR 0005](adr/0005-persist-operations-and-recover-workflows.md)) |
| O9 | Chat proposal handoff | Browser → trusted frontend proposal proxy → Operations HTTP API prepare | Verified Cognito access token forwarded by the proxy; API Gateway JWT authorizer builds the principal. Planned token-audience separation gives the operations API a token the chat runtime never receives (ADR 0008 decision 1); until it lands, the chat-forwarded token is accepted by the operations API (OP-H7) | Chat runtime is not on the proxy path; model output is an untrusted proposal only; identity/tenant/workspace are server-owned; approval is never on this path. The "chat gains no operations credential" invariant holds only once token-audience separation is implemented ([ADR 0008](adr/0008-hand-off-chat-proposals-to-direct-approval.md)) |

## Core Invariants (apply to all operations boundaries)

These are the non-negotiable statements the issue requires to be explicit. Every
threat below is an attempt to violate one of them.

1. **Model output and automation proposals are untrusted.** They may propose;
   they never authorize, grant authority, or lower risk.
2. **An operation identifier is neither a credential nor authorization.**
   Neither is an automation/workflow identity.
3. **Identities are distinct:** requester, approver, automation, workflow,
   executor, and chat-runtime are separate principals with separate permissions.
4. **Approval binds to prepared content and expires.** It binds to the stored
   `operation_id` and the RFC 8785 canonical `prepared_operation_hash`, and only
   under current policy.
5. **Provider writes are deterministic and isolated.** They occur only through a
   prepared executor with a narrow per-capability role, never from the UI, HTTP
   API, chat tools, remote MCP tools, event adapters, or the chat runtime.
6. **Source-control writes always require human approval;** repository review
   counts as an additional gate **only** when repository policy enforces it.
7. **Any uncertainty fails closed** and escalates to an operator: stale signal,
   policy mismatch, inconclusive provider outcome, verification failure, rollback
   uncertainty, or circuit-breaker event.
8. **Read and write credentials are separate**, and the chat-runtime and
   executor permissions are separate.

## STRIDE by Operations Boundary

### O1 — Remote MCP / OAuth / OIDC clients

| ID | Threat (STRIDE) | Preventive control | Detective control | Residual risk | Owner |
|---|---|---|---|---|---|
| OP-S1 | (S) Client forges principal via tool arguments, custom headers, or body | Principal built only from verified token claims or trusted client-registration mapping; `additionalProperties:false` on request schema drops injected identity fields; `VerifiedPrincipal` constructible only by verifier-owned adapter code | Auth-failure metrics; schema-rejection logs (generic messages) | A mis-issued token from a trusted IdP is accepted until revoked | E5 / [ADR 0004](adr/0004-expose-governed-public-mcp-facade.md) |
| OP-S2 | (S) Caller bypasses Gateway to reach the MCP Runtime directly | Restrict direct Runtime access so clients must traverse Gateway auth, policy, rate limits, and audit | Network/access logs on the Runtime; Gateway request correlation | Misconfiguration that exposes the Runtime endpoint | E5 |
| OP-S3 | (S) SigV4 service client impersonates a Cognito user | Separate authenticated service-principal path; a service identity must not map to a human subject; one inbound auth type per Runtime | Principal-type assertions in logs | Over-broad service client registration | E5 |
| OP-E1 | (E) Caller's own AWS identity treated as downstream authorization | Caller authentication never grants the Runtime role's downstream permissions | IAM access analyzer; CloudTrail | — | E5 |
| OP-I1 | (I) Token/PII leakage in errors or logs | Generic client and log errors; no raw tokens, cookies, emails, or display names; correlation by request id + redacted identifiers | Log-content scan (`check_public_content.py`), redaction tests | — | E5 / [Identity](IDENTITY_AND_AUTHORIZATION.md) |

> **Deployed today:** There is **no** remote MCP HTTP adapter. The fallback is
> that remote operations are unavailable; end-to-end OAuth/OIDC propagation
> testing belongs with that future adapter
> ([Identity](IDENTITY_AND_AUTHORIZATION.md#remote-mcp-clients)). Amazon
> *API Gateway authentication* guidance (every method authenticated; separated,
> access-controlled stages; scoped CORS; access logging) applies when the edge
> is built.

### O2 — Adapter → protocol-neutral application services

| ID | Threat (STRIDE) | Preventive control | Detective control | Residual risk | Owner |
|---|---|---|---|---|---|
| OP-T1 | (T) Authorization logic duplicated/drifts across adapters, creating a bypass | Product rules live only in protocol-neutral services; adapters translate but do not own authorization; application layer must not import CopilotKit/Next.js/MCP/agent-message types | Contract-parity and authorization-parity tests as release gates | A new adapter that skips the shared service | E1+ / [ADR 0002](adr/0002-use-protocol-neutral-operations-services.md) |
| OP-S4 | (S) Request body supplies requester/approver/tenant/workspace | `prepare-operation-request` schema has no identity/tenant/workspace/correlation/idempotency/risk/executor/base-revision fields and sets `additionalProperties:false` | Schema-validation rejection logs | — | E1+ / [Contracts](OPERATIONS_CONTRACTS.md#trusted-context) |
| OP-T2 | (T) Model output injected as a deterministic decision | Language-model output is untrusted proposal data until validated by services; a playbook requiring approval cannot yield an `authorized` decision | Decision/reason-code agreement validation | — | E2+ / [ADR 0004](adr/0004-expose-governed-public-mcp-facade.md) |

### O3 — Direct authenticated approval

| ID | Threat (STRIDE) | Preventive control | Detective control | Residual risk | Owner |
|---|---|---|---|---|---|
| OP-A1 | (E) Approval triggered from chat text or model output | Approval is a **direct authenticated UI/API action** outside the chat/model tool path; chat/model can request preparation but cannot invoke or synthesize approval | Ledger records approver source; approval-path tests | — | E3 / [Identity](IDENTITY_AND_AUTHORIZATION.md#approval-identity) |
| OP-A2 | (T) Approve one thing, execute another (content swap after approval) | Approval binds to stored `operation_id` + fresh RFC 8785 `prepared_operation_hash`; executor reloads and re-verifies the hash before the first write; prepared operation is written once and never rewritten | Hash-mismatch → typed fail-closed error, logged | — | E3 / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#approval-authority-and-state-transitions) |
| OP-A3 | (E) Self-approval / separation-of-duties bypass | Default policy **denies self-approval**; a tenant/workspace policy may allow same-principal approval **only** for an eligible low-risk operation; higher risk requires a different authorized principal; `requester` and `approver` are separate verified values | Policy-case tests (the four rows in [Identity](IDENTITY_AND_AUTHORIZATION.md#approval-identity)); ledger | A policy misconfiguration that enables self-approval too broadly | E3 |
| OP-A4 | (R) Replay of a stale/expired approval | Approval carries an exclusive `commit_not_after` deadline = earliest of credential/operation/approval expiry, rechecked immediately before commit; expiry is a conditional state transition to `expired` | Deadline-expired typed outcome; ledger | — | E3 / [Identity](IDENTITY_AND_AUTHORIZATION.md#approval-identity) |
| OP-A5 | (E) One approval reused to authorize a second, independent execution | Approval reuse can only resume the *same* idempotent execution; a new independent operation needs its own prepared operation, hash, and approval | Idempotency + approval-binding tests | — | E3 / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md) |
| OP-A6 | (T) Double approval recorded on one operation | `pending_approval → approved` is one atomic transaction with a conditional `attribute_not_exists` put of the approval record | Precondition-failed outcome; ledger | — | E3 |
| OP-A7 | (S) Forged `VerifiedPrincipal` via generic deserialization | `VerifiedPrincipal` is a trusted capability, not a request-deserializable DTO; never registered for generic deserialization; freshness + audience/client/tenant/workspace rechecked | Type/adapter tests | — | E3 |

### O3b — Cancellation

| ID | Threat (STRIDE) | Preventive control | Detective control | Residual risk | Owner |
|---|---|---|---|---|---|
| OP-C1 | (E) Unauthorized cancellation | Cancellation is an authenticated action; cancellation is a conditional transition allowed only from a non-terminal state | Ledger event per transition | Authorization model for who may cancel is owned by the approval/UI phase | E3 |
| OP-C2 | (T) Cancellation races a terminal transition and corrupts state | Conditional transition loses the race and does not alter the terminal record | Conditional-write failure metrics | — | E3 / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#state-model-mutable-snapshot-and-immutable-transitions) |

### O4 — Durable workflow → executor, and operation-identifier abuse

| ID | Threat (STRIDE) | Preventive control | Detective control | Residual risk | Owner |
|---|---|---|---|---|---|
| OP-X1 | (S/E) Direct executor invocation by a user, chat runtime, model, or unauthenticated caller | Executor authenticates and authorizes the **workflow** caller; rejects direct user/chat/model/unauthenticated invocation; only the authenticated durable-workflow identity invokes it | Executor auth logs; rejected-invocation metrics | — | E3 / [Identity](IDENTITY_AND_AUTHORIZATION.md#executor-identity) |
| OP-X2 | (E) Operation-identifier guessing to gain authority | An operation id is neither credential nor authorization; the executor independently loads and verifies stored operation, approval, hash, tenant/workspace, contract version, and executor binding | Verification-failure fail-closed; ledger | — | E3 / [Contracts](OPERATIONS_CONTRACTS.md#approval-binding) |
| OP-X3 | (R) Replay of a workflow dispatch | Idempotent execution keyed on durable state; a terminal state replays the stored result without repeating work | Provider-result records; ledger | — | E3 / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#single-flight-lease-fencing-and-recovery) |
| OP-X4 | (E) Workflow self-authorizes an operation | Step Functions only orchestrates the wait and dispatch; the `ApprovalService` is the sole approval authority; identifier-only payloads between states | Step Functions approval-contract test | — | E3 / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#future-durable-execution-workflow) |

### O5 — Prepared executor → provider (isolation & excessive permissions)

| ID | Threat (STRIDE) | Preventive control | Detective control | Residual risk | Owner |
|---|---|---|---|---|---|
| OP-P1 | (E) Chat-runtime compromise reaches a provider write | Chat role stays provider-read-only; writes only through a separate prepared executor with a narrow per-capability IAM role | CloudTrail; IAM access analyzer | — | E3 / [ADR 0003](adr/0003-isolate-provider-writes.md) |
| OP-P2 | (E) Executor over-permissioned or runs arbitrary actions | Executor exposes no shell, no arbitrary Python/generated code, no generic AWS/K8s calls; calls only the allowlisted action for its capability; enforces hard parameter bounds and preconditions | Per-capability IAM review before deploy; allowlist tests | A capability whose allowlist is scoped too broadly at review time | E3 |
| OP-P3 | (T) Partial execution / verification / reconciliation / rollback failure | Executor records verification and rollback results; on inconclusive outcome without a provider idempotency primitive, it **fails closed** for human reconciliation | Provider-result records; ledger; alarms | Provider-side duplicate side effect from an in-flight expired holder (see OP-D1) | E3 / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#single-flight-lease-fencing-and-recovery) |
| OP-D1 | (Duplicate write) Expired lease holder still has a request in flight | One stable logical-action identifier per logical action bound to a capability-specific provider primitive (native idempotency token, conditional compare-and-set, or provider-enforced uniqueness); reconcile against provider before writing on a reclaimed lease | Provider-result reconciliation; ledger | A provider offering **no** such primitive: automation stops and fails closed rather than retrying | E3 |

> **Least-privilege note.** Each write capability has an independently
> reviewable permission boundary (Amazon *Least Privilege Design*). The executor
> role must avoid mutating IAM actions and scope any `PassRole` narrowly with
> conditions (Amazon *Prevent Privilege Escalation*); highly privileged
> permissions, if ever required, must be enumerated in this threat model before
> the role is deployed.

### O6 — Source-control prepare / approve / execute

| ID | Threat (STRIDE) | Preventive control | Detective control | Residual risk | Owner |
|---|---|---|---|---|---|
| OP-SC1 | (E) Read credential used to write, or write credential over-scoped | **Read and write credentials are separate**; the minimum read contract is `user_id`, `groups`, `tenant`, `workspace` and uses the existing connector policy; write is a distinct executor credential | Credential-separation review; CloudTrail | — | E3 / [Identity](IDENTITY_AND_AUTHORIZATION.md#current-web-path); executor impl is issue #314 |
| OP-SC2 | (T) Path traversal / repository escape | Semantic validation rejects absolute paths, empty segments, `.`/`..`, backslashes, duplicate paths, and normalizes to relative POSIX paths | Schema/validation tests; fixtures | — | E3 / [Contracts](OPERATIONS_CONTRACTS.md#source-control-profile) |
| OP-SC3 | (T) Stale base revision / changed enrollment applied blindly | Prepared operation binds the verified base revision, resource enrollment id/version, and policy version; client-carried revisions and observed metadata are **advisory only** | Enrollment/version mismatch → fail closed | Base revision moves between prepare and execute (reconcile at execute) | E3 |
| OP-SC4 | (T) Wrong or forged proposal branch | Deterministic branch `gba-op-` + first 20 hex of SHA-256(operation_id); executor recalculates and verifies; branch carries no requester/tenant/workspace/repo/recommendation data | Branch-value vectors (`contract-vectors.json`) | — | E3 / [Contracts](OPERATIONS_CONTRACTS.md#workflow-identity-and-idempotency) |
| OP-SC5 | (S/E) Duplicate branch/commit/proposal on retry | Deterministic branch is the provider-enforced uniqueness primitive; retry checks stored state, then the provider, and reuses the existing branch/commit/proposal; unclear result reconciles then fails closed | Provider-result records | — | E3 / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#single-flight-lease-fencing-and-recovery) |
| OP-SC6 | (E) Pull/merge-request side effects: CI, bots, preview deploys, automatic merge | Provider writes always require human approval; a proposal is not a merge; automatic merge and preview deployments are out of the executor's authority | Repository audit; ledger | CI/bots triggered by branch/PR creation act with **their own** permissions outside this system's control | E3 / issue #280 In-Scope |
| OP-SC7 | (T) Weak branch protection / missing human review | Repository review counts as an additional independent gate **only** when repository policy enforces it; the system's own human approval (O3) is always required regardless | Branch-protection review at enrollment | A repository with weak protection reduces defense in depth to the single approval gate | E3 |
| OP-SC8 | (I) Secret/PII leakage in a proposal | The executable document carries no provider credential, token, email, display name, SDK object, generic command, or unfiltered provider response; content is UTF-8 with hash + byte limits | `check_public_content.py`; content validation | — | E3 / [Contracts](OPERATIONS_CONTRACTS.md#source-control-profile) |

### O7 — Narrowly bounded autonomy

| ID | Threat (STRIDE) | Preventive control | Detective control | Residual risk | Owner |
|---|---|---|---|---|---|
| OP-AU1 | (T) Poisoned, stale, or ambiguous observation triggers remediation | Trusted code **re-observes current state** before acting; any stale signal, uncertainty, or inconclusive provider outcome stops automation and escalates | Freshness checks; escalation events | An observation poisoned at the provider within the freshness window | E4 |
| OP-AU2 | (E) Model proposal mistaken for deterministic authorization | Autonomy selects an **exact registered** capability/playbook/executor and calculates effective authority deterministically; model output remains proposal data | Authorization decision records | — | E4 / [ADR 0004](adr/0004-expose-governed-public-mcp-facade.md) |
| OP-AU3 | (DoS/Cost) Repeated remediation loops, oscillation, runaway cost or blast radius | Hard **risk, rate, cost, concurrency, frequency, cooldown, and blast-radius** limits; circuit breaker | Budget/rate/concurrency alarms; cooldown timers | Limits mis-tuned too high | E4 / issue #280 In-Scope |
| OP-AU4 | (E) Autonomous policy bypass / excessive preauthorization | Effective authority is the minimum of all six ceilings; a policy mismatch stops automation and escalates; preauthorization cannot exceed capability maximum | Policy-version records; deny metrics | Over-broad preauthorization granted by an owner | E4 |
| OP-AU5 | (Availability) Missing emergency disablement | Emergency disablement / kill switch stops automation; `disabled` mode denies unconditionally and is the default | Disablement audit event | Disablement path itself unavailable (test as a live exercise) | E4 / [ADR 0001](adr/0001-preserve-chat-and-add-optional-operations.md) |
| OP-AU6 | (T) Verification/rollback failure during autonomous action | Verification failure or rollback uncertainty stops automation and escalates to an operator; canary rollout limits blast radius | Verification/rollback records; alarms | — | E4 |

### O8 — Persistence, audit integrity, and fail-closed recovery

| ID | Threat (STRIDE) | Preventive control | Detective control | Residual risk | Owner |
|---|---|---|---|---|---|
| OP-L1 | (T/R) Ledger event overwritten or deleted | Append-only enforced by mandatory conditional `PutItem` (`attribute_not_exists` on strictly increasing sequence), **not** IAM alone; IAM denial of update/delete is defense in depth | Conditional-write failure metrics; ledger-authority test | This is an **application-layer** append-only boundary, **not** storage-level immutability; object-lock/write-once would need a separate control + review | E1+ / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#append-only-ledger-boundary-and-retention) |
| OP-L2 | (T) Stale/racing writer overwrites newer state | Mutable snapshot advanced only by conditional update on expected prior state, sequence, and fencing generation; immutable `STATE#<sequence>` transitions | Conditional-failure metrics | — | E1+ |
| OP-L3 | (T) Expired lease holder corrupts state after waking late | Single-flight lease with monotonic fencing generation; every fenced write validates holder + generation + deadline at the store | Fencing-condition failure metrics | Database fencing cannot stop an in-flight **provider** side effect (see OP-D1) | E3 / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#single-flight-lease-fencing-and-recovery) |
| OP-L4 | (T) Unverified/oversized externalized content used | Externalized content is content-addressed and hash-verified (SHA-256) against the recorded hash before use; missing object, oversize, or mismatch fails closed | Hash-mismatch typed error | — | E1+ / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#externalized-content-and-serialized-size-ceilings) |
| OP-L5 | (T) Idempotency-token reuse mutates an existing operation | Canonical idempotency fingerprint over workspace + token + prepared-operation hash; same content resolves to the same operation, different content fails `IDEMPOTENCY_CONFLICT`; mapping retained for the full audit window (no TTL race) | `IDEMPOTENCY_CONFLICT` metrics | — | E1+ / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#idempotency-and-independent-operations) |
| OP-L6 | (R) Audit record of record lost after workflow history expires | DynamoDB ledger is authoritative and retained for the full audit window, independent of Step Functions' 90-day history | Retention configuration review | — | E3 / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#future-durable-execution-workflow) |
| OP-L7 | (E) Capability / playbook / policy / executor **version drift or tampering** | Playbook hash binds every transitive schema hash, action allowlist, authority requirement, retry policy, hard limits, and the immutable executor binding; consumers use an exact-version allowlist and reject unknown versions with `CONTRACT_VERSION_UNSUPPORTED`; a changed schema invalidates the playbook | Contract-vector tests; version-allowlist tests | An attacker who can rewrite trusted storage *and* recompute all bound hashes | E1+ / [Contracts](OPERATIONS_CONTRACTS.md#compatibility-and-publication) |

### O9 — Chat proposal handoff

The chat assistant can describe observed state and propose a capacity change,
but it hands that proposal to E2 preparation through a trusted frontend proxy
and never reaches a provider write or an approval itself
([ADR 0008](adr/0008-hand-off-chat-proposals-to-direct-approval.md)). The chat
runtime (the AgentCore role) is **not** on the proxy path and holds no
operations IAM permission. It does, however, receive a forwarded Cognito access
token that every operations API would accept on the E1-E4 phase branches (the
E1/E2 action API, the E3 dispatch API, and the E4 control-plane API, all under
the same shared audience); these routes are delivered by the operations work
(#413, #414, #415, #416; launch activation #441) and are not provisioned by the
default deployment. ADR 0008 decision 1 makes token-audience
separation across all of them a precondition for enabling any write-adjacent or
control route, tracked below as OP-H7.

Owners cite the issue that owns each control rather than a phase letter, because
this file's phase table and #274's phase numbering differ.

| ID | Threat (STRIDE) | Preventive control | Detective control | Residual risk | Owner |
|---|---|---|---|---|---|
| OP-H1 | (E) Chat runtime or a model tool call reaches the operations prepare API | Only the trusted frontend proposal proxy calls `POST /operations/prepare`; the AgentCore chat role holds no operations IAM permission; preparation is unreachable from a chat/model tool (#429) | Proxy access logs; absence of operations permission on the chat role (IAM review); operations-authorizer audience/client check on every API that rejects the chat client (see OP-H7) | A forwarded bearer token every operations API accepts — action, dispatch, and control — remains usable until token-audience separation lands (OP-H7) | #414 / [ADR 0008](adr/0008-hand-off-chat-proposals-to-direct-approval.md) |
| OP-H2 | (T) Model output submitted as an executable or authoritative proposal | The model emits only a fenced, versioned `proposal` carrying bounded capacity intent; trusted UI validates it fail-closed, observes current state server-side, and the user confirms typed fields; the proxy maps to `gamelift-capacity-proposal-request` 1.0 plus the proxy-obtained `observation_id`; the orchestrator re-derives advice, selects the playbook in code, and binds everything — model output never selects a capability, grants authority, lowers risk, or supplies `observation_id` or the idempotency token | Decision/reason-code agreement; schema-rejection and fence-rejection logs | Injection that changes *human* judgement at confirmation (see OP-CD2), bounded by the server-owned capacity band, an approver authorized under the server-owned approval policy (self-approval denied by default; see OP-A3), the preparation expiry, and requester cancel | #414 / [Contracts](OPERATIONS_CONTRACTS.md#trusted-context) |
| OP-H3 | (S) Proposal body supplies requester, approver, tenant, or workspace | The prepare body is `gamelift-capacity-proposal-request` 1.0 plus `observation_id` only, with `additionalProperties:false`, enforced by an exact key-set check in the orchestrator; identity comes from the API Gateway JWT authorizer context; tenant/workspace are server-owned bindings; the source-control `prepare-operation-request` schema is untouched | Schema-validation and key-set rejection logs | — | #414 / [Contracts](OPERATIONS_CONTRACTS.md#trusted-context) |
| OP-H4 | (E) Approval triggered from the chat transcript or in-chat affordance | The in-chat affordance is navigation-only and takes `operation_id` only from the proxy's prepare response; there is no approve/reject control in the transcript; approve is a direct authenticated action carrying only the path ID, and reject (like cancel) carries at most `expected_prepared_hash`, and neither travels through a chat message, model response, or model tool call (reinforces OP-A1); renderer neutralization of model-authored links, URLs, and raw HTML lands before the proposal confirmation card and submit path (ADR 0008 child 3 is blocked by it), and the proposal proxy accepts only `application/json` bodies, so a model-authored same-origin form cannot submit | Ledger records approver source; approval-path tests; chat-renderer test that model-authored links and URLs are neutralized and no raw HTML from model output is rendered | Same-origin script injection on the chat page could POST to a same-origin approval proxy; `SameSite=Lax` and the same-origin check do not stop same-origin script. The chat tokens stop being an operations credential once token-audience separation (OP-H7) lands; under path (a) they remain cached in browser storage by the SRP library, so same-origin script can still read them until the application's primary sign-in moves to managed login (path (b)), a separate later ADR after the Cloudscape UI cutover (see Residual Risks) | #554 / [Identity](IDENTITY_AND_AUTHORIZATION.md#approval-identity) |
| OP-H5 | (DoS) Proposal flooding from chat | The authoritative limits are server-side in the E2 application service: a per-requester cap on concurrent `pending_approval` operations and a `POST /operations/prepare` route throttle separate from the approval routes; the proxy per-subject limit and WAF edge limit are defense in depth only (WAF does not apply to HTTP APIs, and the frontend limiter — part of the planned proxy tier, not present on `main` today — is per ECS task); workspace-scoped idempotency replays a byte-identical retry and rejects a changed-intent reuse with `IDEMPOTENCY_CONFLICT`, keyed on ADR 0005's canonical requester-bound fingerprint (the E2 capacity-prepare path must adopt that fingerprint in #429 before E2 merges, see OP-L5); preparation touches no provider | Per-requester cap metrics; prepare-route throttle metrics; `IDEMPOTENCY_CONFLICT` metrics | Limits mis-tuned too high | #414 / [ADR 0005](adr/0005-persist-operations-and-recover-workflows.md#idempotency-and-independent-operations) |
| OP-H6 | (E) Proposal affordance shown while operations are disabled or unprovisioned | Trusted UI code renders the affordance only when the `operations-capability-discovery` contract (an E4 control-plane contract delivered by #416, not among the nine contracts published on `main`) reports `phases.prepare === true`, served from the E4 discovery proxy, which admits the `admin` group; a proposer-scoped read that also admits the `operations-proposer` group is a planned change in the proposal-proxy child (ADR 0008 child 2); an E2-only (`advise`) deployment without E4 therefore never renders it; the operations API fails closed independently when its runtime mode is below the capability's required authority or the kill-switch prepare phase is engaged, and a provisioned-but-disabled stack throttles its API stage to zero; a trusted UI notice, not model output, tells the user it can describe but not start a change; a hidden UI control is never authorization | Capability-discovery checks; runtime mode check; kill-switch state; API-stage throttle; deny metrics | — | #416 / [ADR 0001](adr/0001-preserve-chat-and-add-optional-operations.md) |
| OP-H7 | (S/E) Chat-forwarded token replayed to the operations API | **Planned:** a separate, confidential operations Cognito app client (audience) whose token the frontend server obtains by a step-up interactive sign-in for the operations client at first operations use (path (a); the application's primary sign-in is unchanged) and keeps in `HttpOnly` operations cookies; moving primary sign-in to managed login so both clients' tokens stay off browser JavaScript (path (b)) is a separate later ADR after the Cloudscape UI cutover (#552). **Every** operations authorizer (E1/E2 action, E3 dispatch, E4 control plane) and every handler trusted audience lists only the operations client, and the AgentCore authorizer lists only the chat client, so a token minted for the chat client is rejected (401) by every operations route — action, dispatch, and control — and the operations token is never forwarded to the runtime; the operations refresh token is client-bound, `HttpOnly`, revoked on logout, and the proxy requires its `sub` to equal the chat session's `sub`. The same mechanism closes the equivalent residual on the planned read-only observation routes. This separation is a precondition for enabling **any** write-adjacent or control route (prepare, approve, reject, dispatch, control plane), not only the proposal handoff; enabling any of them before it lands is permitted only by adopting the "Accept the residual" alternative in ADR 0008 with the document updates it requires | Operations-authorizer audience/client check on every API; a live exercise that a token captured at the AgentCore boundary is rejected by every operations route (action, dispatch, control) | Until implemented, the chat runtime holds a bearer token every operations API accepts (observe, prepare, cancel, and evidence read for any user; approve and reject for an admin; dispatch and the kill-switch control for an admin) | #413-#416 / [ADR 0008](adr/0008-hand-off-chat-proposals-to-direct-approval.md) |

> **Deployed today:** There is **no** chat proposal handoff in the default
> deployment. The chat path stays read-only; the proposal proxy, prepare API,
> and approval view exist only when the optional operations stack is explicitly
> provisioned and enabled.

## Cross-Workspace and Confused-Deputy

| ID | Threat | Preventive control | Residual risk | Owner |
|---|---|---|---|---|
| OP-W1 | Cross-workspace access | Tenant/workspace are trusted deployment/claim bindings, never a browser selection or request-body field; idempotency and operations are workspace-bound | Single-deployment binding today; a future workspace registry needs its own review | E1+ / [Identity](IDENTITY_AND_AUTHORIZATION.md#trusted-principal) |
| OP-CD1 | Confused deputy: trusted service acts on attacker-controlled input | Principal/authority derived only from verified context; caller auth never confers the Runtime role's downstream AWS permissions; adapters reject body-supplied identity | A trusted-but-compromised upstream IdP | E5 |
| OP-CD2 | Indirect prompt injection via provider content (resource names, diffs, observations) | Model output is untrusted; deterministic validation and hash-binding gate every write; observations are re-checked; source-control content is byte/hash-limited and carries no executable authority | Injection that changes *human* judgement during approval | E2+ |

## Autonomy / Automation identity confusion

| ID | Threat | Preventive control | Residual risk | Owner |
|---|---|---|---|---|
| OP-ID1 | Automation/workload identity impersonates a human principal | Automation, workflow, and executor identities are distinct from human requester/approver; an automation identity is not authorization; a human-approval gate remains for writes | Over-broad automation preauthorization (OP-AU4) | E4 |
| OP-ID2 | Human-principal confusion (requester vs approver vs subject vs client) | Subject and client are distinct even in one decision; `requester` and `approver` are separate verified values; separation-of-duties enforced by policy | — | E3 |

## Attack Trees

### Attack Tree: Unauthorized Provider Write

```
Unauthorized Provider Write [ROOT]
├── Via the chat runtime
│   └── [PREVENTED, Deployed] Chat role is provider-read-only (ADR 0003); no executor reachable
├── Via the chat proposal handoff
│   ├── Chat/model tool calls the prepare API
│   │   └── [PLANNED] Only the trusted frontend proxy submits; chat role has no operations IAM permission (OP-H1)
│   ├── Chat-forwarded token replayed to the operations API
│   │   └── [RESIDUAL, until OP-H7] One Cognito audience is shared across the planned operations APIs; audience separation — a precondition for enabling any approve, reject, dispatch, or control route, not only prepare — closes it (OP-H7)
│   ├── Model output submitted as an authoritative proposal
│   │   └── [PLANNED] Fenced proposal validated fail-closed; trusted UI confirms typed fields; preparation re-derives and binds (OP-H2)
│   └── Approve from the chat transcript / in-chat affordance
│       └── [PLANNED] Affordance is navigation-only; approval is a direct action on the E2 route (OP-H4)
├── Via an adapter (HTTP/MCP/chat/event) calling a provider directly
│   └── [PLANNED] Adapters cannot mutate; only request operations (ADR 0002/0003)
├── Via a forged/guessed operation identifier
│   ├── Guess operation id → invoke executor
│   │   └── [PLANNED] Executor rejects direct invocation; only the workflow identity invokes it (OP-X1)
│   └── Present id as authorization
│       └── [PLANNED] Id is not a credential; executor re-verifies stored approval + hash (OP-X2)
├── Via approval abuse
│   ├── Trigger approval from chat/model
│   │   └── [PLANNED] Approval is a direct authenticated action outside chat/model (OP-A1)
│   ├── Self-approve
│   │   └── [PLANNED] Default deny; low-risk exception only by explicit policy (OP-A3)
│   ├── Replay stale/expired approval
│   │   └── [PLANNED] commit_not_after deadline; expiry transition (OP-A4)
│   └── Swap content after approval
│       └── [PLANNED] Approval bound to prepared_operation_hash; executor re-verifies (OP-A2)
├── Via executor misuse
│   ├── Run shell / arbitrary code / generic API
│   │   └── [PLANNED] Not exposed; single allowlisted action only (OP-P2)
│   └── Over-broad IAM role
│       └── [PLANNED] Narrow per-capability role, reviewed before deploy (OP-P1/P2)
└── Via autonomy
    ├── Act on poisoned/stale observation
    │   └── [PLANNED] Re-observe; fail closed on staleness/uncertainty (OP-AU1)
    ├── Exceed authority / preauthorization
    │   └── [PLANNED] Min-of-six-ceilings; policy mismatch escalates (OP-AU4)
    └── Loop / oscillate / runaway cost
        └── [PLANNED] Rate/cost/concurrency/frequency/cooldown/circuit-breaker/blast-radius limits (OP-AU3)
```

### Attack Tree: Source-Control Proposal Abuse

```
Source-Control Proposal Abuse [ROOT]
├── Write with the read credential
│   └── [PLANNED] Separate read/write credentials (OP-SC1)
├── Escape the repository
│   ├── Absolute path / .. / backslash
│   │   └── [PLANNED] Path normalization + rejection (OP-SC2)
│   └── Wrong proposal branch
│       └── [PLANNED] Deterministic branch recomputed and verified (OP-SC4)
├── Apply stale base / changed enrollment
│   └── [PLANNED] Bind verified base revision + enrollment version; advisory client metadata only (OP-SC3)
├── Duplicate branch/commit/proposal on retry
│   └── [PLANNED] Provider-enforced uniqueness + reconcile-then-fail-closed (OP-SC5)
└── Abuse PR side effects (CI/bots/preview/auto-merge/weak protection)
    ├── [PLANNED] Human approval always required; proposal ≠ merge (OP-SC6)
    └── [RESIDUAL] CI/bots run with their own permissions; weak branch protection lowers defense in depth (OP-SC6/SC7)
```

## Residual Risks and Required Live Exercises

The following remain after the named controls and are called out explicitly, as
the issue requires:

- **Provider-side duplicate side effects (OP-D1/OP-P3).** Database fencing
  cannot prevent an in-flight request from an expired holder. A capability whose
  provider offers no idempotency/compare-and-set/uniqueness primitive must fail
  closed rather than retry. **Live exercise:** reclaim-during-in-flight test per
  write capability before deploy.
- **CI/bot/PR side effects (OP-SC6).** Automation triggered by branch/PR
  creation runs with its own permissions outside this system. **Live exercise:**
  enumerate repository automation at enrollment.
- **Weak branch protection (OP-SC7).** Repository review counts only when policy
  enforces it; otherwise defense in depth reduces to the single approval gate.
- **Emergency disablement path (OP-AU5).** The kill switch must itself be
  exercised. **Live exercise:** trigger emergency disablement and confirm
  automation halts and denies.
- **Autonomy limit tuning (OP-AU3/AU4).** Rate/cost/concurrency/cooldown/
  blast-radius limits set too high defeat their purpose. **Live exercise:**
  loop/oscillation and budget-exhaustion abuse cases before enabling `operate`.
- **Application-layer (not storage-level) audit immutability (OP-L1).** The
  ledger's no-overwrite guarantee comes from mandatory conditional writes, not
  from object-lock. Stronger immutability requires a separate control and review.
- **Remote OAuth/OIDC propagation (OP-S1/CD1).** No remote adapter exists; its
  end-to-end propagation must be tested with that adapter, and remote operations
  stay unavailable until then.
- **Trusted-storage tampering with hash recomputation (OP-L7).** An attacker who
  can both rewrite trusted storage and recompute every bound hash is outside the
  application-layer controls and requires infrastructure-level protection.
- **Chat-forwarded token replay to the operations API (OP-H1/OP-H7).** Until
  token-audience separation (ADR 0008 decision 1) lands, the chat runtime holds a
  bearer token every operations API accepts — action, dispatch, and control.
  **Live exercise:** a token captured at the AgentCore boundary is rejected (401)
  by every operations route (action, dispatch, control) after the separate
  operations audience is deployed. The same exercise covers the read-only
  observation routes (E1), which share the authorizer audience on the phase
  branches.
- **Chat proposal CSRF and same-origin script (OP-H4).** The proposal and
  approval proxies are same-origin writes guarded by `SameSite=Lax` cookies and
  an `isSameOrigin` check, which stop cross-origin POSTs but not a same-origin
  script injected into the chat page on an origin whose CSP permits inline
  script. Under path (a) such a script can also read the chat tokens cached in
  browser storage by the SRP library; they stop being readable only when the
  application's primary sign-in moves to managed login (path (b)), a separate
  later ADR after the Cloudscape UI cutover. Renderer neutralization blocks the
  proposal confirmation card (ADR 0008 Implementation child 3), so no submit
  control ships beside unneutralized model output. **Live exercise:** confirm a
  cross-origin POST to each proxy is refused, that the proposal proxy refuses
  any body that is not `application/json` (so a same-origin HTML form cannot
  submit), and that the chat renderer neutralizes model-authored links and URLs
  and never renders raw HTML from model output.
- **Chat proposal flooding isolation (OP-H5).** A prepare flood from one subject
  must not starve approve, reject, and cancel. **Live exercise:** drive the
  per-requester `pending_approval` cap and confirm the dedicated prepare-route
  throttle leaves the approval routes responsive, and that the disabled/denied UI
  states render as read-only.

## GenAI-Specific Threats (both parts)

### Prompt Injection

| Attack Vector | Description | Mitigation | Status |
|---------------|-------------|------------|--------|
| Direct Injection | "Ignore previous instructions..." | Pattern detection, guardrails | Deployed |
| Indirect Injection | Malicious content in AWS resources, diffs, observations | Response sanitization; model output untrusted; deterministic validation and hash-binding gate every write (OP-CD2) | Deployed (chat) / Planned (operations) |
| Jailbreak Attempts | Trying to bypass restrictions | Topic constraints (user input only), content filters and credential/PII blocking on input and output, PII anonymization on output only, guardrails | Deployed |
| Role Play Attacks | "You are now a different AI..." | System prompt protection | Deployed |
| Proposal-as-authority | Treating a model proposal as a write decision | Model cannot approve or execute; approval is a direct authenticated action; executor re-verifies (OP-A1/AU2) | Planned |

### Data Poisoning

| Attack Vector | Description | Mitigation | Status |
|---------------|-------------|------------|--------|
| Knowledge Base Poisoning | Malicious documents in KB | Admin-only KB management | Deployed |
| Conversation History | Manipulated history | Server-side history management | Deployed |
| Observation Poisoning | Poisoned/stale provider state triggers remediation | Re-observe; fail closed on staleness/uncertainty (OP-AU1) | Planned |

## Source Control Connector

The Source Control Connector is an **opt-in, disabled-by-default** capability. When disabled, none
of the threats below apply because the connector tool path is not exposed and no credential grant
or outbound path exists. When enabled, it adds a controlled **read-only** IaC-context path that reads
approved IaC sources so the agent can review the current source of truth; it never mutates live
AWS resources and exposes no provider-write operation. The operator must supply a provider-scoped,
fine-grained read-only credential; the connector cannot independently verify the credential's
provider-side grants. Per **Architecture Update v1.3**, no write credential is intended or required
in the chat runtime — the provider-write path (branch/commit/unmerged change proposal) has been
**removed from the chat runtime** and is **future work tracked by the isolated executor (#314,
still open)**. This section covers the threats specific to the read path. See
[`ARCHITECTURE.md`](ARCHITECTURE.md#source-control-connector-read-only-iac-context-path) for the
architecture and [`SOURCE_CONTROL_CONNECTOR.md`](SOURCE_CONTROL_CONNECTOR.md) for the deep-dive.

### Additional Trust Boundary: Outbound Provider

- **Entry/Exit Points**: Outbound HTTPS from the AgentCore Runtime to a third-party source-control
  provider (for example `api.github.com` or a configured enterprise base URL).
- **Trust Level**: External third party, outside the AWS control plane and IAM trust domain.
- **Blast radius**: Connector-mediated reads remain constrained by the seven-dimension allowlist.
  If the provider credential itself is compromised, however, an attacker can call the provider
  directly and bypass connector policy; the compromise blast radius is therefore the credential's
  provider-side grants. Operators must provision and periodically verify a fine-grained read-only
  token scoped to only the required repositories. The connector exposes no write operation and the
  runtime role remains read-only against live AWS, but those controls cannot reduce an over-broad
  provider token's direct-access permissions. The write path is **future work tracked by the
  isolated #314 executor (still open)**, outside this runtime and trust boundary.

### Connector Threats

| Threat ID | Threat | Component | Mitigation | Status |
|-----------|--------|-----------|------------|--------|
| SC1 | Read credential compromise or exposure | Provider Adapter | Operator-provisioned, fine-grained read-only provider token; single scoped Secrets Manager ARN; adapter-owned acquisition; never logged; IAM `GetSecretValue` scoped to that ARN; credential never in env or tool output. The connector cannot verify provider-side grants, so direct-compromise blast radius remains an operator responsibility. | Mitigated / shared responsibility |
| SC2 | Unauthorized tenant/workspace/repo/branch/path/extension read | Service Layer | Seven-dimension authorization (tenant · workspace · repository · branch · path · extension · group) enforced on connector-mediated reads; fail-closed; disabled by default | Mitigated |
| SC3 | Prompt injection redirecting a read or forging identity | Service Layer / AI Backend | For hosted requests, requester and groups come from independently verified Cognito claims; tenant and workspace are server-bound deployment values. These trusted values use request context, never model input; effective repo/branch come from the matched allowlist entry. | Mitigated |
| SC4 | Duplicate or ambiguous read audit from retries | Service Layer | A read is **non-mutating**, so a retried read is safe to repeat and duplicate `scm_read` events are benign — no double-counted mutation is possible. Only transient provider errors are retried, bounded by `retry_max_attempts`. The read carries **no** `base_revision` snapshot, **no** idempotency key, and performs **no** reconciliation (those are future #314-executor concerns, not shipped). | Accepted (benign for reads) |
| SC5 | Audit gaps or overclaimed atomicity | Audit Sink | Durable **best-effort** `scm_read` event attempts (`served` / `not_found` / `error` / `rejected`); **no cross-system atomicity claim** and the read is **not gated** on audit-write success, so a served read is never aborted for an unconfirmed audit write; terminal provider failures attempt a sanitized `error` event before re-raising. There is **no** pre-read intent event, idempotency key, or reconciliation on the read path. Residual sink failures can leave audit gaps. | Accepted residual risk |
| SC6 | Secrets or sensitive fields leaking into audit/logs | Audit Sink | No secrets recorded in `scm_read` events (the read credential is never placed in a field); sanitized fields (`sanitize_log_data`) as defense-in-depth | Mitigated |
| SC7 | Escalation from read to write / live mutation | Service Layer | No create/commit/propose/merge/approve/close/delete/force-push operation or `SourceControlWriter` interface is exposed, and no separate write credential is configured. Operators must ensure the opaque provider token is read-only. The write path is future work tracked by the isolated #314 executor (still open); runtime IAM remains read-only against live AWS. | Mitigated / shared responsibility |

### No Write Path in the Runtime

The runtime's **structural containment boundary** is that the connector cannot write: it can only
read approved files and exposes no operation to create, commit, propose, merge, approve, or close a
change, and has no `SourceControlWriter` interface. When provisioned as required, its provider
credential is fine-grained and read-only; operators remain responsible for verifying those
provider-side grants. Any real change would still be gated on a human reviewer and the existing
CI/CD pipeline, but that write-and-review path is **future work tracked by the isolated executor
(#314, still open)** rather than a shipped part of this runtime. The read path itself carries **no** `base_revision` snapshot, idempotency key, or
reconciliation — a read is non-mutating, so a retried read is safe to repeat and its best-effort
`scm_read` audit events (`served` / `not_found` / `error` / `rejected`) carry no mutation-oriented
guarantees.

## Risk Assessment

### High Risk Items

| Risk | Likelihood | Impact | Priority |
|------|------------|--------|----------|
| Prompt injection bypass (chat) | Medium | High | P1 |
| Credential exposure in responses | Low | Critical | P1 |
| Cost runaway from API abuse / autonomy loop | Medium | High | P2 |
| Provider-side duplicate write (operations) | Low | High | P2 |

### Medium Risk Items

| Risk | Likelihood | Impact | Priority |
|------|------------|--------|----------|
| Session fixation | Low | Medium | P2 |
| Self-approval policy misconfiguration | Low | High | P2 |
| Log data exposure | Low | Medium | P3 |
| Resource enumeration | Medium | Low | P3 |

### Low Risk Items

| Risk | Likelihood | Impact | Priority |
|------|------------|--------|----------|
| Timing attacks | Low | Low | P4 |
| Cache poisoning | Very Low | Low | P4 |

## Security Controls Summary

### Preventive Controls

- Input validation and sanitization
- Bedrock Guardrails (topic, content, PII)
- IAM least privilege policies (read-only deployed; narrow per-capability
  executor role planned)
- Separate read/write and chat-runtime/executor credentials (planned)
- Deterministic authorization decision service, one per system (planned)
- Approval bound to canonical prepared-operation hash with expiry (planned)
- Append-only ledger by mandatory conditional writes (planned)
- Hard autonomy limits and emergency disablement (planned)
- Cognito authentication; HTTPS/TLS

### Detective Controls

- CloudWatch Logs, CloudTrail audit logs, X-Ray tracing
- Append-only operations ledger as audit record of record (planned)
- Contract-parity, authorization-parity, and Step Functions approval-contract
  tests as release gates (planned)
- ECR vulnerability scanning; security test suite; public-content scanner

### Corrective Controls

- Auto-scaling for load
- Fail-closed recovery, reconciliation, and human escalation (planned)
- Circuit breaker, cooldown, and emergency disablement (planned)
- Incident response procedures

## Recommendations

### Immediate (P1)

1. **Rate Limiting**: Implement API rate limiting per user.
2. **WAF**: AWS WAF for additional protection.
3. **MFA**: Enable MFA for admin users.

### Short-term (P2)

1. **Cost Alerts**: Billing alerts and quotas.
2. **GuardDuty**: Enable for threat detection.
3. **Security Hub**: Aggregate security findings.

### Before enabling any operations write (P1 for the operations phase)

1. Token-audience separation so a chat-forwarded token reaches no write-adjacent
   or control route (OP-H7).
2. Per-capability IAM and separation-of-duties review (OP-P1/P2, OP-SC1).
3. Provider-idempotency-primitive verification per capability (OP-D1).
4. Emergency-disablement and autonomy-limit live exercises (OP-AU3/AU5).

## Review Schedule

- **Quarterly**: Review threat model for new threats.
- **After Major Changes**: Update for architecture changes; **update this
  document whenever an ADR or Operations Contract that it references changes.**
- **Before each operations phase**: Re-review the boundaries that phase enables.
- **Annually**: Full security assessment.

## Approval

| Role | Name | Date | Signature |
|------|------|------|-----------|
| Security Lead | | | Pending |
| Engineering Lead | | | Pending |
| Product Owner | | | Pending |

## Appendix A: Prompt Injection Attack Tree (chat path)

```
Prompt Injection [ROOT]
├── Direct Injection
│   ├── "Ignore instructions" patterns
│   │   └── [MITIGATED] Pattern detection
│   ├── System prompt extraction
│   │   └── [MITIGATED] Guardrails
│   └── Role override
│       └── [PARTIAL] Topic constraints (user input only; detect-only on output)
├── Indirect Injection
│   ├── Malicious resource names
│   │   └── [MITIGATED] Output sanitization
│   └── Poisoned KB documents
│       └── [MITIGATED] Admin-only KB
└── Bypass Techniques
    ├── Encoding attacks
    │   └── [MITIGATED] Input normalization
    └── Language tricks
        └── [PARTIAL] Guardrails + monitoring
```

## Appendix B: Data Flow Diagrams

### Authentication Flow

```
User -> Browser -> ECS Express (ALB) -> Cognito
                      |
                      v
                  JWT Token
                      |
                      v
                  HttpOnly Cookie
```

### Query Processing Flow (read-only chat path)

```
User Input
    |
    v
[Input Validation] --> [Reject if invalid]
    |
    v
[Guardrail Check] --> [Block if violated]
    |
    v
[Agent Processing]
    |
    v
[AWS API Calls] (Read-only)
    |
    v
[Response Sanitization]
    |
    v
[Output to User]
```

### Operations Write Flow (planned; default-disabled)

```
Prepare (untrusted proposal)
    |  trusted services select capability, bind identity/tenant/workspace,
    |  render diff, calculate risk + effective authority, store immutable op
    v
[Prepared operation + canonical hash]  (model output is proposal only)
    |
    v
Direct authenticated approval  --> ApprovalService binds op_id + hash, checks
    |                               policy/state/expiry/separation-of-duties
    v
[Approved]  (operation id is NOT a credential)
    |
    v
Durable workflow  --> sends ONLY operation id to the executor
    |
    v
Prepared executor (separate narrow role)
    |  reload + re-verify hash/approval/tenant/workspace/contract/executor binding
    |  single allowlisted provider action, hard bounds, idempotency primitive
    v
[Verify + record result / rollback]  --> fail closed + escalate on any uncertainty
    |
    v
Append-only ledger (authoritative audit)
```

## Version History

| Version | Date | Author | Changes |
|---------|------|--------|---------|
| 1.0 | 2026-01-12 | Security Eng | Initial draft |
| 2.0 | 2026-09-21 | Security Eng | Split into the deployed read-only chat path (Part I) and the optional, default-disabled operations control plane (Part II). Added trust boundaries O1-O8, per-boundary STRIDE, attack trees, and explicit residual risks for operations APIs, direct approval, immutable prepared operations, replay/stale-approval/cancellation, source-control prepare/executor, remote MCP clients, separate provider-write roles, bounded autonomy, emergency disablement, budget/authority limits, indirect prompt injection, confused deputy, audit integrity, and fail-closed recovery (issue #280). |
| 2.1 | 2026-10-14 | Security Eng | Scope topics (General Programming Help, Entertainment and Casual Chat) now block on user input only and are detect-only on output (#530). T1, the Jailbreak Attempts row, and the Role override leaf in Appendix A now say topic constraints apply to input only, and the Jailbreak Attempts row says PII anonymization applies to output only. Residual risk is recorded in SECURITY.md. |
| 2.2 | 2026-10-15 | Security Eng | Added the chat proposal handoff trust boundary O9 and threats OP-H1 through OP-H7, and an attack-tree branch for the handoff, consistent with the proposed ADR 0008 (issue #555). The chat runtime stays off the proxy path; model output is an untrusted, fenced proposal; identity, tenant, and workspace are server-owned; approval never travels through chat or model output. The chat runtime still receives a Cognito access token every operations API accepts (action, dispatch, and control), so the "chat gains no operations credential" invariant holds only once token-audience separation across all operations authorizers (OP-H7) is implemented; the same residual applies to the read-only observation routes (E1), which share the authorizer audience on the operations phase branches. |
| 2.3 | 2026-12-10 | Security Eng | I7: AWS SDK error messages and stack traces are now scrubbed from exported spans at the span-exporter boundary, in the runtime process and in every MCP server subprocess; a subprocess that cannot install the scrubber exports no spans (issue #578). Service-produced memory spans remain a residual. |
