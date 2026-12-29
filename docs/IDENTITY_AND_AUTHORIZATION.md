# Identity and Authorization

This document defines the trusted identity boundary for the current
observation path and for the optional operations control plane. It does not
enable operations or change the customer sign-in experience.

## Current Web Path

The production request path is:

```text
Cognito access token
  -> Next.js API adapter (verifies the token, builds the trusted principal,
     applies the admin/users group gate)
  -> bearer-token AgentCore invocation (Cognito access token)
  -> AgentCore JWT authorizer
  -> runtime token check (verifies the same token again, applies the
     admin/users group gate)
  -> backend request context rebuilt from the verified token and
     server-side tenant/workspace bindings
```

The API adapter verifies access and ID tokens with separate
`aws-jwt-verify` verifiers. The access verifier enforces the user pool,
application client, signature, expiration, and `token_use=access`. When an ID
token cookie is present, it is separately verified and bound to the access
token by `sub`. Hosted chat generation requires a verified ID token;
connectivity probes (`GET`/`HEAD`) need only the verified access token.

Authorization uses only the verified access token. The ID token supplies
presentation data such as email to the UI; its groups do not grant backend
authority.

The current Cognito sign-in flow is unchanged. Observation authorization uses
the access token's `cognito:groups` claim, so a custom OAuth scope migration is
not required.

## Trusted Principal

The adapter constructs this immutable context:

| Field | Trusted source | Rule |
|---|---|---|
| `user_id` | Access-token `sub` | Required; identifies the human subject |
| `client_id` | Access-token `client_id` | Must exactly match `COGNITO_CLIENT_ID` |
| `audience` | Access-token `aud`, otherwise `client_id` | Must match `GBAW_COGNITO_AUDIENCE`, or `COGNITO_CLIENT_ID` when `GBAW_COGNITO_AUDIENCE` is unset; the current deployment binds it to the application client |
| `groups` | Access-token `cognito:groups` | Array of nonempty strings; absent becomes an empty array |
| `scopes` | Access-token `scope` | Space-delimited scopes; absent becomes an empty array |
| `tenant` | Server environment `GBAW_TENANT_ID` | Required deployment binding |
| `workspace` | Server environment `GBAW_WORKSPACE_ID` | Required deployment binding |

Subject and client are distinct even when both participate in an authorization
decision. Tenant and workspace are initial single-deployment bindings, not a
browser selection or a new workspace registry.

The adapter rejects malformed or mismatched claims. It returns service
unavailable when the trusted tenant/workspace binding is missing. Request
bodies, CopilotKit data, chat text, model output, and tool arguments cannot
override principal fields.

### Frontend Group Gate

After building the principal, the adapter requires the access token's
`cognito:groups` to contain `admin` or `users`. A verified caller in neither
group receives `403` with `Access not provisioned`. Outside the local bypass
described below, the adapter also refuses with `401` if it reaches this point
without a trusted principal, so a verifier result with no claims cannot skip
the group gate (`handler` in `ui/src/pages/api/copilot/chat.ts`).

The adapter forwards the verified access token to AgentCore only in the
`Authorization: Bearer` header. The request body still carries a
`user_context` object for presentation and local development. In hosted mode
it also includes copies of the principal fields and an `is_admin` flag. The
hosted runtime does not use those copies for authority.

## Runtime Verification

The hosted AgentCore runtime is created with a Cognito JWT authorizer whose
discovery URL is the user pool issuer and whose allowed client is the
application client (`AGENTCORE_AUTHORIZER_CONFIG` in `scripts/deploy.sh`, and
`$agentCoreAuthorizerConfig` in
`scripts/powershell/Public/Deploy-GameAgent.ps1`). Both paths launch the
runtime with `--request-header-allowlist Authorization`, which is how the
token reaches agent code; without it, every request fails verification.
The runtime does not rely on the authorizer alone. After the AWS credential
readiness check and body input validation, every invocation outside the local
bypass has `invoke_agent` in `backend/src/agentcore_main.py` call
`verify_cognito_runtime_identity` (`backend/src/runtime_identity.py`), which:

- reads only the forwarded `Authorization` header and requires the `Bearer`
  scheme; body fields and custom passthrough headers are not inputs;
- requires the deployment bindings `GBAW_COGNITO_ISSUER` (an `https://` issuer)
  and `GBAW_COGNITO_CLIENT_ID`, and rejects the request when either is missing
  (both deployment paths resolve them from the base stack's Cognito outputs);
- verifies the RS256 signature against the issuer's JWKS, the issuer, and
  expiry (30-second leeway), and requires `sub`, `iss`, `client_id`,
  `token_use`, `exp`, and `iat`;
- requires `token_use=access` and `client_id` equal to
  `GBAW_COGNITO_CLIENT_ID`. It does not check `aud`, because Cognito access
  tokens carry the application client in `client_id`; and
- rejects a malformed `sub`. For `cognito:groups` and `scope`, a string value
  is first split on whitespace and a value of any other non-list type is
  treated as empty; the request is then rejected if any entry is not a
  string, is empty, is duplicated, or is longer than 256 characters. The
  frontend is stricter on type and looser on duplicates: it accepts only an
  array for `cognito:groups` and only a string for `scope`, and it removes
  duplicate entries instead of rejecting them.

The runtime then requires the verified groups to contain `admin` or `users`,
the same gate as the frontend. A verification failure or a missing group
returns the same generic identity-verification message, and the orchestrator
does not run. The runtime checks the Cognito bindings on each request, not at
startup, and returns these rejections as the invocation's text response
rather than as an HTTP error status. A runtime with missing bindings therefore
starts normally and rejects every request; monitor the runtime's
`Rejected request` warning log lines rather than HTTP status codes.

Neither tier checks token revocation. Removing a user from `admin` or `users`,
or signing the user out, takes effect at both tiers when the current access
token expires.

With a verified identity, the runtime rebuilds every authority field of the
request context from the token and the deployment bindings:

| Field | Verified source |
|---|---|
| `user_id`, `actor_id` | Verified `sub` |
| `client_id` | Verified `client_id` |
| `audience` | A copy of the verified `client_id`; the token's `aud` is not checked |
| `groups` | Verified `cognito:groups` |
| `scopes` | Verified `scope` |
| `tenant` | `GBAW_TENANT_ID` |
| `workspace` | `GBAW_WORKSPACE_ID` |

The runtime `audience` field is not a verified audience and must not satisfy
an audience check. The frontend can bind an expected audience through
`GBAW_COGNITO_AUDIENCE`; the runtime does not receive or enforce that value.

Both deployment paths always pass `GBAW_TENANT_ID` and `GBAW_WORKSPACE_ID` to
the runtime and the same values to the frontend stack. They resolve them
through `config/load_deployment_settings.py`, which uses `default-tenant` and
`default-workspace` when they are not set. A runtime deployed some other way
with either binding unset also falls back to those defaults
(`backend/src/config/settings.py`), while the frontend returns `503` when its
bindings are missing. Set both explicitly for any deployment outside the
provided scripts.

`validate_user_context` (`backend/src/utils/security.py`) still allowlists and
bounds the body's `user_context` keys, but in hosted mode those values supply
only presentation fields such as `username` and `display_name`, and the memory
session ID. The request context also carries the whole validated body as
`user_info`, including any `groups`, `is_admin`, `tenant`, and `workspace` the
caller sent. `user_info` is unverified caller input: never read it for
authorization. No current code does, so body identity cannot elevate or
replace an authority field.
When shared cost-report snapshots are enabled, a body `user_id` that differs
from the verified subject is rejected (`resolve_scope_actor` in
`backend/src/agents/cost_report_scope.py`).

The minimum source-control read contract is `user_id`, `groups`, `tenant`, and
`workspace` from that rebuilt context. Read authorization must use it and the
existing connector policy; it must not create another workspace model or
accept identity through tool input.

Tests: `backend/tests/unit/test_runtime_jwt_identity_unit.py` covers the
verifier. The hosted-identity cases in
`backend/tests/unit/test_agentcore_startup_unit.py` cover missing bindings,
the group gate, and the bypass flag being ignored in hosted mode;
`test_invoke_agent_with_context` checks that body groups, tenant, and
workspace are replaced by verified values, and
`test_shared_mode_rejects_actor_mismatch` checks the cost-report actor check.

## Local Identity Bypass

Local development has no Cognito sign-in in front of the backend, so each side
has its own explicit bypass. Neither may be enabled or emulated in a hosted
environment.

**Frontend.** The adapter skips access-token verification only when
`NODE_ENV` is not `production` and `NEXT_PUBLIC_SKIP_AUTH=true`
(`verifyAccessToken` in `ui/src/pages/api/copilot/chat.ts`). `NODE_ENV` alone
is not enough, because a hosted preview build can also be non-production.
Under the bypass there is no trusted principal, so the group gate does not
apply and no groups, tenant, or workspace are forwarded. The same gate also
turns off the same-origin check on state-changing requests (`isSameOrigin` in
`ui/src/utils/csrf.ts`). When it calls a local runtime, the adapter sends a
`user_id` derived from the frontend server process's AWS STS identity, which
is the same for every caller; it does not identify the HTTP caller.

**Runtime.** `invoke_agent` skips `verify_cognito_runtime_identity` only when
`GBAW_ALLOW_LOCAL_IDENTITY_BYPASS=true` and `GBAW_HOSTED_RUNTIME` is not
`true` (`ALLOW_LOCAL_IDENTITY_BYPASS and not HOSTED_RUNTIME`). These two
environment flags are the only guard on the runtime bypass.
`GBAW_HOSTED_RUNTIME=true` on its own enforces verification on every request,
whatever the bypass flag says. Both flags are read in
`backend/src/config/settings.py` and default to `false`.
`scripts/dev/start.sh` sets the bypass and forces `GBAW_HOSTED_RUNTIME=false`;
both deployment environment builders set `GBAW_HOSTED_RUNTIME=true`
(`scripts/deploy.sh` and
`scripts/powershell/Private/New-GameAgentAgentCoreEnvArgs.ps1`). Under the
bypass the runtime takes `user_id`, `groups`, `scopes`, `client_id`,
`audience`, `tenant`, and `workspace` from the validated body `user_context`,
with `user_id` defaulting to `anonymous`. If shared cost-report snapshots are
configured, the request is still rejected, because shared reuse requires a
verified actor.

The two runtime flags also decide the listener address
(`resolve_runtime_host` in `backend/src/config/settings.py`). A local run binds
`127.0.0.1`. A hosted run binds all interfaces only when the bypass is off.
`GBAW_HOSTED_RUNTIME=true` together with
`GBAW_ALLOW_LOCAL_IDENTITY_BYPASS=true` raises `RuntimeBindError` at startup.
This is a guard against configuration drift: hosted mode already ignores the
bypass for every request. `backend/tests/unit/test_runtime_bind_unit.py`
covers these cases.

**What the bypass means.** With the bypass on, neither tier authenticates its
caller. The frontend and the runtime accept requests from anything that can
reach them, the runtime takes groups, tenant, and workspace from the request
body, and every invocation runs with the developer's AWS credentials. The
loopback bind limits which hosts can connect; it is not authentication. Use
the bypass only on a single-user development machine, keep both listeners on
loopback (no published ports, tunnels, or proxies), and do not enable the
source-control connector or point the runtime at accounts holding sensitive
data while the bypass is on.

## Approval Identity

The protocol-neutral approval boundary in `operations.identity` and
`operations.approval` now enforces these separate values:

- `requester`: copied from a fresh verified principal when the immutable
  operation is prepared;
- `approver`: copied from the fresh verified principal supplied separately for
  the direct approval action; and
- `prepared_operation_hash`: freshly calculated from the validated stored
  operation and recorded with the approval.

An approval action remains a direct authenticated UI or API action outside the
chat and model tool path. Its complete untrusted payload contains only an
operation identifier. `ApprovalService` loads the stored document and hash,
checks its contract, `pending_approval` state, expiry, policy version, and
requester boundary, then constructs the approval record from verified context.
Chat text and model output can request preparation but cannot invoke or
synthesize approval.

`VerifiedPrincipal` may be constructed only by verifier-owned adapter code
after cryptographic access-token verification. It is a trusted capability, not
a JSON data-transfer object, and must never be registered for generic request
deserialization. The application boundary checks credential freshness and
trusted audience, client, tenant, and workspace configuration; it never
accepts a token or principal mapping from the approval payload.

The service rechecks credential and operation expiry immediately before commit.
The approval store receives expected state and hash plus an exclusive
`commit_not_after` deadline equal to the earliest credential, operation, or
approval-record expiry, and returns a typed recorded, precondition-failed, or
deadline-expired outcome. Only exact outcome enum members are accepted; raw
string values fail closed. Its durable implementation must enforce all three
conditions in the same atomic transaction that records the approval and state
transition.

The default policy denies self-approval. A tenant/workspace policy may
explicitly allow the same principal to approve an eligible low-risk operation.
Higher-risk operations require a different authorized principal. The
operations implementation must cover at least these policy cases:

| Requester and approver | Explicit low-risk self-approval policy | Result |
|---|---:|---|
| Different | Either | Continue with approver authorization checks |
| Same | Disabled or absent | Deny |
| Same | Enabled and operation is eligible | Allow one approval for the stored hash |
| Same | Enabled but operation is ineligible | Deny |

Reusing an approval for changed content, another hash, another requester,
another tenant/workspace, or an expired operation is denied. Versioned
prepared-operation and approval schemas are defined by issue
[#277](https://github.com/aws-solutions-library-samples/guidance-for-game-backend-and-infrastructure-agentic-workflows/issues/277).

## Remote MCP Clients

The preferred remote MCP path uses OAuth 2.0 or OIDC bearer tokens. Its HTTP
adapter must verify issuer, signature, expiration, token use, audience, and
client before constructing the same principal context. Tenant/workspace may
come from verified claims or a trusted client-registration mapping, never from
MCP tool arguments.

If a remote adapter cannot establish subject or service identity, client,
audience, tenant, and workspace from trusted sources, it must not expose
operations. SigV4 service clients require a separate authenticated service
principal path and must not impersonate a Cognito user.

There is no remote MCP HTTP adapter in the current deployment. End-to-end
OAuth/OIDC propagation testing therefore belongs with that adapter; the
fallback today is to keep remote operations unavailable.

## Executor Identity

The durable workflow and prepared executor use an authenticated service
identity distinct from requester and approver. The workflow sends only an
operation identifier. The identifier is not a credential.

Before any provider action, the executor must authenticate and authorize the
workflow caller, load the operation from trusted storage, and verify the stored
hash, approval, tenant/workspace, contract version, and executor binding. It
must reject direct user, chat-runtime, model, and unauthenticated invocations.
Issue [#314](https://github.com/aws-solutions-library-samples/guidance-for-game-backend-and-infrastructure-agentic-workflows/issues/314)
owns that implementation.

## Logging

Application logs record request/correlation IDs, bounded metrics, and
operation outcomes only. They do not contain prompt text, extracted names,
semantic-memory content, email addresses, display names, raw Cognito subjects,
or raw session/thread identifiers.

- Agents run without the default Strands stdout printer
  (`callback_handler=None`), so streamed model text and tool names are not
  written to stdout, which the hosted runtime ships to its log group. A static
  test checks every `Agent(...)` construction.
- Correlation uses a per-request ID. The backend binds the AgentCore runtime
  request ID into every log record for the duration of an invocation. Where a
  log line must stay tied to a specific principal or session across lines, it
  carries a bounded, non-reversible token rather than the raw value: the backend
  uses `redact_identifier()` in `backend/src/utils/security.py` (a keyed
  HMAC-SHA-256 prefix over a random per-instance key) and the frontend uses
  `redact()` in `ui/src/utils/logger.ts`. The backend HMAC key is generated from
  `os.urandom` on first use, never at import, and is never read from the
  environment. The runtime discards any key created before an instance's first
  invocation (`backend/src/utils/runtime_instance.py`), so on AgentCore Runtime
  platform version V2, where instances are restored from one startup snapshot,
  each instance uses its own key. A token is stable only within a single
  instance and does not correlate across instances, restarts, or tiers. The
  frontend also logs AgentCore's service request ID from the `x-amzn-RequestId`
  response header, which identifies the invocation to the service; it comes
  from a different header than the request ID the runtime container logs, so
  the two are not known to match and it is treated as a service-call identifier
  rather than a cross-tier correlation key. That value is not derived from
  caller identity or content and is logged normalized rather than redacted.
- Every externally influenced log field is normalized before emission so
  carriage returns, line feeds, other C0/C1/DEL control characters, the Unicode
  line and paragraph separators, and bidirectional-formatting controls cannot
  create additional log records or reorder a rendered line. The backend
  normalizes every record once at the logging sink (the logger patcher applies
  `normalize_log_value()`); the frontend logger strips the same classes in
  `logInfo`, `logError`, `logWarning`, `logDebug`, and `redact`.
- The AgentCore SDK's own log handler would otherwise emit the raw runtime
  session ID on every invocation; `agentcore_main` wraps its formatter so the
  serialized `sessionId` is replaced with a bounded token while `requestId` is
  kept.
- Semantic-memory logging records only outcomes and counts, never extracted
  names, memory content, or raw actor identifiers.
- The request-handling error paths that can see prompt or identity values — the
  AgentCore entrypoint, the orchestrator (including the model-loop failure over
  the user prompt), the specialists, agent timing, and semantic memory — record
  the exception class name, a typed, sanitized error code, the request ID, and a
  bounded list of `module:function:lineno` raise-site frames (no message,
  locals, arguments, source text, or file paths) through
  `log_sanitized_exception()`, never the exception message, since a provider or
  SDK error body can quote caller values. The bounded raise-site frames restore
  bug triage without reintroducing caller- or provider-authored content. The
  full rendered traceback is emitted only when debug logging is explicitly
  enabled (a non-production switch). Authentication errors are generic to clients
  and logs. Separately governed diagnostic paths that do not carry prompt or
  identity values retain the exception message to classify the failure: startup
  credential and container pre-warm checks and the memory-ID config read in
  `agentcore_main`, the Cost Explorer diagnostic path, the cost-report
  snapshot store's DynamoDB failure paths, and the Bedrock Prompt Management
  load fallback. The GameLift specialist's AWS SDK calls do not keep the
  message: each failure logs only a code-owned operation name, the typed error
  code, and a correlation token (`log_sanitized_failure()` in
  `backend/src/agents/gamelift_projections.py`). Prepared
  operations and executor payloads must not contain tokens, email addresses, or
  display names.

A static regression test
(`backend/tests/unit/test_log_static_regression_unit.py`) scans every module in
`backend/src` so a future prompt/identity/session log is caught in review, and
includes self-tests over known bypass shapes so the guard cannot quietly stop
working.

## References

- [Amazon Cognito access-token claims](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html)
- [API Gateway JWT authorizer validation](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-jwt-authorizer.html)
