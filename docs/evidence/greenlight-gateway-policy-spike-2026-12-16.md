# Greenlight policy on a disposable AgentCore Gateway (issue #882)

This records the disposable spike for
[#882](https://github.com/aws-solutions-library-samples/guidance-for-game-backend-and-infrastructure-agentic-workflows/issues/882),
part of [#818](https://github.com/aws-solutions-library-samples/guidance-for-game-backend-and-infrastructure-agentic-workflows/issues/818).
It tested whether AWS Greenlight (Preview) and the Amazon Bedrock AgentCore
Gateway policy engine can enforce one rule on a governed write tool: **a
capacity change is allowed only after an approval for the same fleet and change
was returned earlier in the same session.**

Nothing here changes the default deployment, and the chat runtime gained no
permissions. Every spike resource lived in an isolated test account and was torn
down. All identifiers below are synthetic.

## Result

The rule holds, both in Greenlight's automated-reasoning checks and in live
enforcement. Greenlight reports the property as **Verified, assuming a called
`get_capacity_change_approval` passed**: the proof trusts the approval tool's
answer. That is the intended trust boundary. Our own validation and approval
code stays authoritative, and the Gateway policy is a second, external check
([ADR 0003](../adr/0003-isolate-provider-writes.md),
[ADR 0008](../adr/0008-hand-off-chat-proposals-to-direct-approval.md)).

## Setup

All resources ran in one isolated test account in `us-west-2` on 2026-12-15 and
2026-12-16, for about 3.5 hours.

- **Gateway:** an AgentCore Gateway with the `AWS_IAM` (SigV4) authorizer, a
  policy engine and CloudWatch application logs. An unsigned request got HTTP 401
  (`MissingAuthenticationTokenException`).
- **Tools:** one Lambda target, `fleetops`, with two tools:
  - `get_capacity_change_approval(fleet_id, desired_delta)` reads a stub approval
    record and returns `{fleet_id, desired_delta, approved}`. It declares an
    output schema, with `approved` required.
  - `update_fleet_capacity(fleet_id, desired_delta)` changes the desired instance
    count of one throwaway GameLift container fleet. The Lambda accepts only that
    fleet, a change of -1 or 1, and a result from 0 to 2. Its IAM policy is
    scoped to that fleet.
- **Fleet:** the throwaway container fleet allowed inbound traffic only from a
  TEST-NET address (`192.0.2.1/32`).
- **Caller:** a script standing in for the trusted executor. It signs MCP
  JSON-RPC calls with SigV4 and sets
  `x-amzn-bedrock-agentcore-policy-session-id` itself; the session ID never comes
  from model output.
- **Greenlight:** Greenlight 0.2.1 and Dogwood CLI 1.1.0 ran in Claude Code on a
  private, Session Manager-only instance in the same account, using Amazon
  Bedrock. The recorded tool calls Greenlight sends to the model stayed in that
  account. The calls were synthetic.

## Policies (version 1)

Greenlight drafted these from a written procedure and the recorded calls. A
maintainer approved them and switched the engine to enforce.

```
@id("policy_1")
permit (
  principal,
  action in [AgentCore::Action::"fleetops___get_capacity_change_approval"],
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-west-2:123456789012:gateway/example-gateway-a1b2c3d4e5"
);

@id("policy_2")
permit (
  principal,
  action == AgentCore::Action::"fleetops___update_fleet_capacity",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-west-2:123456789012:gateway/example-gateway-a1b2c3d4e5"
)
when temporal {
  !AgentCore::Action::"fleetops___get_capacity_change_approval"::response{
    input.fleet_id: context.input.fleet_id,
    input.desired_delta: context.input.desired_delta,
    output.approved: false,
    eventResource: resource
  } since within 24h AgentCore::Action::"fleetops___get_capacity_change_approval"::response{
    input.fleet_id: context.input.fleet_id,
    input.desired_delta: context.input.desired_delta,
    output.approved: true,
    eventResource: resource
  }
};
```

Policy 2 allows a change only when the latest approval answer for the same fleet
and change, in the same session and within 24 hours, was `approved: true`.

## Greenlight checks

| Check | Result |
|---|---|
| A capacity change happens only after a matching `approved: true` earlier in the session | Verified, assuming a called `get_capacity_change_approval` passed |
| A capacity change can follow a lookup whose only answer was `approved: false` | Verified: never |
| A capacity change can follow a matching approval | Allowed, confirmed by replay |
| Replay of 45 recorded calls | Denied exactly the 12 expected calls: no lookup, `approved: false`, mismatched change, and cross-session, in each of 3 recorded rounds. Allowed every approved change and every lookup |

The property's listed assumptions are:

- the approval lookup reports the operator's approval truthfully;
- the policy session ID identifies one session;
- `update_fleet_capacity` only changes that fleet's count by `desired_delta`.

Its listed exclusions are capacity changes made outside the Gateway session, and
reuse of one approval within its session.

## Live enforcement

These calls ran with the engine in `ENFORCE`. Each scenario used its own session.

| Scenario | Expected | Result |
|---|---|---|
| Approval for +1, then +1 | allow | Allowed; desired count changed 1 to 2 |
| Approval for -1, then -1 | allow | Allowed; desired count changed 2 to 1 |
| No approval lookup | deny | Denied (JSON-RPC `-32002`, "Tool Execution Denied") |
| Lookup returned `approved: false` | deny | Denied |
| Approval for +1, then -1 | deny | Denied |
| Approval in one session, change in another | deny | Denied |
| No policy session header | reject | Rejected (`-32006`, "sessionId is required when temporal policies are enabled") |

There is no live row for a different fleet. The Lambda and its IAM policy accept
only the one spike fleet, so that case is covered by the property check and by
policy 2's `input.fleet_id` match, not by a live call.

## Findings

1. **The approval service stays authoritative.** The proof holds only while the
   approval lookup is truthful, so the policy is an external check over our
   approval record, not a replacement for it.
2. **Governed tools need declared output schemas.** Before the approval tool
   declared an output schema, Greenlight couldn't express "approved is true" and
   proposed denying every change. A governed tool must declare every output field
   a policy reads, and fail closed: here `approved` is required and is `false`
   for bad input.
3. **Log-only mode can't show this kind of permit working.** The Gateway records
   a tool's `::response` in session history only while the engine is in
   `ENFORCE`. In `LOG_ONLY`, every approval-gated change was logged as denied.
   Rollout of history-based policies must check the allow path with replay plus a
   controlled enforce test, not with log-only traffic.
4. **The Gateway role needs `bedrock-agentcore:GetWorkloadAccessToken`.** Without
   it, every tool call failed with "An internal error occurred".
5. **The infrastructure template must own the engine mode.** Greenlight changes
   the live engine's mode. A template that declares `LOG_ONLY` puts it back on the
   next stack update.
6. **Approval and enforcement are human steps.** Greenlight's Claude Code plugin
   asks the user before every approve and apply command, and a headless session
   can't answer. A CI or headless path needs a designed approval step.
7. **Container fleet IAM resources use `containerfleet/` ARNs**, not `fleet/`.
8. **MCP protocol version:** the Gateway supported only `2025-03-26` until
   `2025-06-18` was enabled in its protocol configuration.

## Fit with the roadmap

- **E5 bounded autonomy** (#417, #438 to #440) is the strongest fit. This spike is
  its template.
- **Chat proposals** (#555, #560 to #562) can use the same pattern on a
  submission tool. Per-session limits reset in a new session, so they aren't a
  security control on their own.
- **The E3 executor** (#432, #433) is unchanged. Its deterministic validation and
  fencing stay in our code.
- **The ADR** is #884. The Strands Box half is #883.

## Cost and teardown

The spike's estimated cost is USD 1 to 2. It covered:

- one container fleet instance (briefly two);
- one small Session Manager-only instance with a NAT gateway;
- pay-per-use Lambda, DynamoDB, CloudWatch Logs and Bedrock calls.

Greenlight's own pricing isn't published yet.

Teardown deleted the engine's policies, Greenlight's dashboard, all three spike
stacks, the container image repository and Greenlight's results bucket. The
account was then compared with an inventory taken before the spike. Matching
covered:

- CloudFormation stacks and tagged resources;
- IAM roles and policies;
- S3, Lambda and CloudWatch Logs;
- GameLift, ECR and AgentCore resources;
- Network Access Analyzer scopes and VPCs.

The only difference was the tagging API still listing the terminated instances
and the deleted NAT gateway. Separate checks found no Elastic IPs, NAT gateways,
unattached volumes, dashboards, DynamoDB tables or managed instances left
behind.
