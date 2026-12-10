# ADOT Exporter Credentials at Cold Start (Telemetry Limitation)

This guidance uses the AgentCore-managed AWS Distro for OpenTelemetry (ADOT) for
runtime traces and logs. Under `agentcore launch`, the platform wraps the
entrypoint with `opentelemetry-instrument` and auto-configures the OTLP
exporters, their endpoints, and the SigV4 credential source. The application
code sets **no** exporter, endpoint, or credential configuration (see the ADOT
section of `backend/src/config/settings.py`) — it delegates entirely to the
platform.

## Known limitation (platform/package-owned)

Immediately after a **cold start** (a new runtime instance), the ADOT OTLP
exporter's background export thread can fire before the runtime workload
credential provider is fully seeded. The export request is then signed with no
credentials and the telemetry endpoint rejects it. This surfaces in the
runtime's `otel-rt-logs` stream as, for example:

```text
Failed to load AWS Credentials
Failed to export span batch code: 403, reason: Forbidden
```

(The log-batch variant is `... code: 403 ... Missing Authentication Token`.)

Characteristics of this **transient** behavior:

- It is **bounded to cold start**: each occurrence is adjacent to a new runtime
  instance appearing, and is more likely during concurrent scale-out.
- The **application is unaffected**: the app's own AWS SDK calls (Bedrock,
  GameLift, EKS, Cost Explorer, CloudWatch, DynamoDB) succeed in the same window,
  and the runtime logs show `Found credentials from IAM Role: execution_role`.
- Telemetry **recovers on warm requests**: subsequent exports succeed and traces
  continue to arrive in X-Ray Transaction Search (`aws/spans`).
- Only the affected in-flight batch may be dropped.

This is distinct from the missing-`aws/spans`-log-group failure
(`400 ResourceNotFoundException`), which the deployment addresses in
`scripts/infrastructure/setup-account-observability.sh` and `scripts/deploy.sh`.

## Account-wide setup is scoped and opt-in

The X-Ray trace segment destination, the default X-Ray indexing (sampling) rule,
and the shared CloudWatch Logs resource policy on the AWS-reserved `aws/spans`
log group are **account-wide** settings shared by every X-Ray and Transaction
Search consumer. `scripts/infrastructure/setup-account-observability.sh` (and the
`Invoke-GameAgentAccountObservability` PowerShell function) therefore:

- make **no** account-wide Transaction Search settings change by default *from
  this repository's scripts*.
  The default path reads the current trace destination, detects whether the
  account already supports Transaction Search (destination `CloudWatchLogs` and
  `aws/spans` present), and if it does not, prints an actionable warning —
  recommending the opt-in only when `aws/spans` already exists and the
  destination was read, and otherwise the
  one-time console or destination-toggle step — without failing the deploy for
  that reason alone. (`agentcore launch` runs its
  own Transaction Search setup independently of this opt-in; see "Ownership and
  upstream tracking" below.);
- apply changes only under the purpose-named opt-in
  `GBAW_CONFIGURE_ACCOUNT_OBSERVABILITY=true` (PowerShell:
  `Deploy-GameAgent -ConfigureAccountObservability`), after printing exactly which
  shared settings may change;
- read existing state first and preserve it: Transaction Search is enabled
  additively (never a disable/re-enable toggle), an already-enabled
  `CloudWatchLogs` destination is left unchanged, and an unreadable destination
  makes the opt-in refuse to change it and fail rather than guess. The
  account-wide default indexing (sampling) rule is left unchanged unless
  `GBAW_XRAY_DEFAULT_INDEXING_PERCENT` is set, in which case the prior value is
  printed as a rollback. The shared Logs resource policy uses the project-owned
  name `GameAgentTransactionSearchXRayAccess`; existing policies are listed first,
  so an existing grant (including a legacy `TransactionSearchXRayAccess`) is
  reused instead of duplicated, and the account's 10-policy limit is respected.
  All reads and input validation happen before the first write, and both shells
  check the AWS CLI exit status on every shared mutation: a failed write stops
  the opt-in with a bounded, public-safe diagnostic (operation name and error
  code only) rather than reporting success. A first-time API enable normally
  creates the AWS-reserved `aws/spans` log group, but that is not guaranteed.
  As a safety net, the opt-in fails with the one-time console or toggle step
  rather than reporting success when `aws/spans` is still absent after the
  enable.

## Runtime trace delivery is verified

The per-runtime trace delivery in `scripts/deploy.sh` Step 2b (and
`Invoke-GameAgentTraceDeliveryGated`) binds only when X-Ray Transaction Search is
active, because the delivery destination type is `XRAY` and the account trace
segment destination must be `CloudWatchLogs` and `ACTIVE`. Step 2b first reads
the destination and routes accordingly: when it is `CloudWatchLogs` and `ACTIVE`
it creates the delivery source, destination, and delivery; when it is
`CloudWatchLogs` but not yet `ACTIVE` it waits a bounded, configurable budget
(`GBAW_TRACE_DESTINATION_ACTIVE_MAX_ATTEMPTS` / `_RETRY_SECONDS`) and then
creates it; and when the destination is not `CloudWatchLogs`, never reaches
`ACTIVE` within the budget, or cannot be read, it prints one WARNING naming the
state and skips the delivery without failing the deploy. On a fresh account
`agentcore launch` switches the destination to `CloudWatchLogs`, but the switch
can stay PENDING for several minutes, so a default deploy is not aborted while it
converges; the read-only Step 5c recheck reports the resulting state, and
re-running the deployment once the destination is `ACTIVE` creates the delivery.
When the delivery does run, each mutation distinguishes a genuine already-exists
conflict (idempotent success) from authorization, validation, throttling, and
service errors. Retryable errors are retried with a small bounded backoff; a real
error fails the deployment with a bounded, public-safe diagnostic that names only
the operation. The deployment then queries the delivery with
`aws logs describe-deliveries` (retrying a transient read) and fails unless a
delivery with destination type `XRAY` binds the intended source — whose resources
include the runtime ARN — to the intended destination. The destination ARN is
resolved from the API rather than fabricated.


## Ownership and upstream tracking

Root cause is **platform/package-owned** — the AgentCore-managed ADOT exporter
credential lifecycle at cold start, not this repository's configuration or IAM.
The runtime execution role already grants the telemetry permissions the exporter
needs (`logs:PutLogEvents` on the runtime and spans log groups;
`xray:PutTraceSegments` / `xray:PutTelemetryRecords`), and those permissions are
exercised successfully outside the cold-start window.

Track the exporter credential-availability timing with the AWS Distro for
OpenTelemetry for Python and the Bedrock AgentCore starter toolkit. The related
trace-delivery setup gap is tracked upstream at
`aws/bedrock-agentcore-starter-toolkit` issue 457 (a *different* failure mode).
Separately, `agentcore launch` calls the toolkit's own Transaction Search setup
on every launch — which the deploy script runs in its Step 2 (only on a first
deploy) and Step 5b launches. On every launch, the toolkit may make up to three
shared changes independently of this repository's opt-in, each also when its own
read fails: it adds a
`TransactionSearchXRayAccess` resource policy whenever no policy already has that
exact name (even when this opt-in's own policy already grants access), switches
the account trace segment destination to `CloudWatchLogs` when it is not already
`CloudWatchLogs`, and sets the `Default`
X-Ray indexing rule to 1% sampling when no `Default` rule exists. Because a first-time API enable does not
create the AWS-reserved `aws/spans` log group, that launch-side enable can leave
Transaction Search incomplete; the read-only Step 5c recheck reports it. The
deployment predicts these launch-side changes before every launch and warns
about them, and a fail-closed stop switch
(`GBAW_STOP_ON_ACCOUNT_OBSERVABILITY_CHANGE=true`, PowerShell
`-StopOnAccountObservabilityChange`) can halt the deploy before `agentcore
launch` makes any of these changes. The residual
is that, without the stop switch, the
toolkit still performs this setup during `agentcore launch`; it exposes no flag
to skip only that step.

## Detection (does not suppress)

A read-only detection check surfaces these failures instead of hiding them:

- `backend/src/utils/adot_exporter_auth_detector.py` — pure classification logic
  (unit-tested in `backend/tests/unit/test_adot_exporter_auth_detector_unit.py`
  and `backend/tests/unit/test_adot_exporter_auth_failclosed_unit.py`).
  It matches the exporter auth signatures, **excludes** the unrelated
  `400 / ResourceNotFound` case, clusters near-simultaneous lines into incidents,
  and classifies the result as:
  - `clean` — no exporter auth failures (PASS, exit 0);
  - `transient_cold_start` — a bounded number of incidents, each adjacent to an
    instance transition (WARN, non-blocking, exit 0 — the known behavior above);
  - `persistent` — failures not bounded to cold start, or above the transient
    budget (FAIL, exit 1 — investigate as a real regression, e.g. a broken IAM
    policy or exporter misconfiguration);
  - `unavailable` — the CloudWatch Logs query that feeds the classifier could
    **not run** (bad/absent AWS profile, `AccessDenied`, throttling, a malformed
    query, or a missing log group). This is a distinct, bounded, public-safe
    result reported as WARN (exit 2). It is deliberately **not** reported as a
    clean PASS: a failed query produces zero events, and treating that as "clean"
    would be a **fail-open** bug that hides a broken check. The exporter status
    is simply UNKNOWN until the query can run.
- `scripts/infrastructure/check-exporter-auth.sh` — read-only wrapper that
  fetches the runtime logs and runs the classifier. It captures the log-query
  exit status: on a query failure it emits the `unavailable` WARN (exit 2) with a
  public-safe reason and **never** leaks stderr, ARNs, accounts, or endpoints.
  Run it directly:

  ```bash
  AWS_PROFILE=<profile> AWS_REGION=us-west-2 \
    scripts/infrastructure/check-exporter-auth.sh --runtime-id <runtime-id> --lookback-hours 24
  ```

  It is also invoked by `validate-deployment.sh` as a non-blocking observability
  check after a deployment: exit 0 → PASS, exit 1 → FAIL, exit 2 → WARN
  (shell-level fail-closed behavior is covered by
  `backend/tests/unit/test_check_exporter_auth_script_unit.py`).

## Minimal, public-safe reproduction

The transient credential gap is a startup-timing race in the exporter's SigV4
signing, reproducible in isolation without AgentCore. The following synthetic
example (no account IDs, ARNs, endpoints, or real logs) shows an OTLP HTTP
exporter attempting to sign an export before a credential provider is ready, and
the resulting `403`:

```python
# Synthetic reproduction of the cold-start credential-availability race.
# The exporter's background thread signs and sends before creds are seeded.
import threading
import time

class LazyCredentialProvider:
    """Credentials become available only after `seed_delay_s` (simulated cold start)."""
    def __init__(self, seed_delay_s: float):
        self._ready_at = time.monotonic() + seed_delay_s

    def get_credentials(self):
        if time.monotonic() < self._ready_at:
            return None  # not seeded yet -> request is signed with no credentials
        return {"access_key": "AKIAEXAMPLE", "secret_key": "example-secret"}  # synthetic

def sigv4_sign_and_send(provider):
    creds = provider.get_credentials()
    if creds is None:
        # Endpoint rejects an unsigned request during the gap.
        return 403, "Forbidden"  # ~ "Missing Authentication Token"
    return 200, "OK"

def export_batch(provider, results):
    results.append(sigv4_sign_and_send(provider))

if __name__ == "__main__":
    # Exporter thread fires immediately; credentials seed 200ms later.
    provider = LazyCredentialProvider(seed_delay_s=0.2)
    results = []
    early = threading.Thread(target=export_batch, args=(provider, results))
    early.start(); early.join()
    print("cold-start export:", results[-1])   # -> (403, 'Forbidden')

    time.sleep(0.25)                            # warm: creds now seeded
    export_batch(provider, results)
    print("warm export:      ", results[-1])   # -> (200, 'OK')
```

Expected output:

```text
cold-start export: (403, 'Forbidden')
warm export:       (200, 'OK')
```

This models the observed behavior: an export during the credential-seeding gap
is rejected with `403`, while the next export after seeding succeeds. The fix
belongs in the exporter/platform credential lifecycle (wait for a ready
provider before the first export, or retry the signed request once credentials
resolve); the application should not disable or suppress the exporter.

## AgentCore Runtime V2: telemetry identity across restored instances

On AgentCore Runtime platform version V2 (see
[AgentCore Runtime Platform Version](DEPLOYMENT_GUIDE.md#agentcore-runtime-platform-version-v1-and-v2)),
every instance of a runtime version is restored from one snapshot taken after
startup. The OpenTelemetry SDK is initialized during that startup, so values it
generates then are the same in every instance.

**Known limitation: `service.instance.id` is shared.** The SDK generates the
`service.instance.id` resource attribute as a random UUID when it initializes
and regenerates it only when the process ID changes (after a fork). Restored
instances share the snapshot's process ID, so every instance of a V2 runtime
version reports the same `service.instance.id`, and the same `host.name` and
`process.pid`. A resource cannot be changed after the SDK is initialized without
replacing SDK internals, so the runtime leaves the resource as it is.

**Mitigation: a per-instance span attribute.** The entrypoint registers a span
processor (`backend/src/utils/runtime_instance.py`) that adds
`gbaw.runtime.instance_id` to every span started after the instance's first
invocation. The value is 64 random bits created at that invocation, after the
restore; the instance also logs it once at INFO (`Runtime instance initialized`).
To tell V2 instances apart, group or filter on this attribute or on the session
ID, not on `service.instance.id`. Spans started earlier carry no instance
attribute: startup spans and the inbound server span of each instance's first
request. The attribute holds no content, and the processor does not change the
trace-content redaction described in [`SECURITY.md`](../SECURITY.md).

**Trace and span IDs.** Inside AgentCore Runtime
(`AWS_EXECUTION_ENV=AWS_BedrockAgentCore_Runtime`), `aws-opentelemetry-distro`
0.24.0 and later default `OTEL_PYTHON_ID_GENERATOR` to its own `snapshot_safe`
generator, which already reads every trace and span ID from operating-system
entropy. The entrypoint recognizes that generator and leaves it unchanged, so
hosted trace IDs are random W3C IDs **without** the X-Ray epoch-seconds prefix.

Everywhere else, for example local development, the distro selects its X-Ray ID
generator, which, like the SDK default, draws from Python's `random` module. That
state is part of a V2 snapshot, so restored instances would generate the same ID
sequence. At import the entrypoint makes that generator draw every trace and span
ID from operating-system entropy instead; X-Ray trace IDs keep their
epoch-seconds prefix. In both cases the first invocation also reseeds the
`random` module for other users such as retry jitter.

**Not covered.** OpenTelemetry log records and metrics keep the shared resource
attributes and carry no instance attribute; log records correlate to spans
through their trace and span IDs. The MCP server subprocesses start during
requests, after the restore, so their own SDK resources and ID generators are
created per instance.

## Rollback / disable path

There is no repository-owned exporter configuration to roll back — the exporter
is platform-managed. If a future repository change to observability wiring (for
example, the detection check or the account-observability setup) regresses,
revert that focused change; AgentCore-managed baseline observability continues to
operate while the upstream timing behavior is tracked.

Account-wide Transaction Search settings changes from *this repository's
scripts* are made only under the
`GBAW_CONFIGURE_ACCOUNT_OBSERVABILITY=true` opt-in. (`agentcore launch` performs
its own Transaction Search setup independently; the deployment predicts and warns
about those launch-side changes before every launch, and the fail-closed
`GBAW_STOP_ON_ACCOUNT_OBSERVABILITY_CHANGE=true` stop switch can halt the deploy
before any launch. See "Ownership and upstream tracking".)
The opt-in path prints a
rollback command for the trace destination when it enables Transaction Search,
and for the default indexing rule only when `GBAW_XRAY_DEFAULT_INDEXING_PERCENT`
is set to explicitly change it (printing the prior percentage). To remove the
project-owned resource policy:

```bash
aws logs delete-resource-policy \
  --policy-name GameAgentTransactionSearchXRayAccess --region <region>
```

A legacy `TransactionSearchXRayAccess` resource policy from earlier deploys is
left in place. Delete it only once no other workload relies on it.

Teardown intentionally preserves account-wide observability resources because
they may be shared with other applications.
