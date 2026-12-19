# Guidance for Game Backend & Infrastructure Agentic Workflows

This guidance demonstrates how to build an AI-powered game server management platform using a multi-specialist agent architecture on AWS. It uses Amazon Bedrock AgentCore Runtime with Strands Agents and Model Context Protocol (MCP) servers to provide natural language interaction with AWS game infrastructure services including Amazon GameLift, Amazon EKS, and AWS Cost Explorer.

## Table of Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Cost](#cost)
- [Prerequisites](#prerequisites)
- [Deployment](#deployment)
- [Local Development](#local-development)
- [Usage](#usage)
- [MCP Integration](#mcp-integration)
- [Testing](#testing)
- [Monitoring and Observability](#monitoring-and-observability)
- [Project Structure](#project-structure)
- [Security](#security)
- [Cleanup](#cleanup)
- [Contributing](#contributing)
- [License](#license)
- [Notices](#notices)

## Overview

This solution implements a conversational AI assistant that helps game developers manage AWS infrastructure through natural language queries. A central orchestrator agent routes requests to domain-specific specialist agents, each equipped with MCP servers or AWS SDK tools for their respective AWS services.

Key capabilities:

- **GameLift Management** -- Fleet monitoring, scaling configuration, and game session analysis
- **EKS/Kubernetes Operations** -- Cluster management, pod monitoring, and troubleshooting
- **Cost Intelligence** -- Spending analysis, forecasting, and optimization recommendations
- **Optional Source Control Connector** -- Disabled-by-default, read-only IaC retrieval through a
  connector tool capability rather than a fourth long-term domain agent; the current runtime uses a
  model-backed compatibility specialist to route to the tool. See
  [Source Control Connector](docs/SOURCE_CONTROL_CONNECTOR.md)
- **Conversation Memory** -- Session-scoped context with optional cross-session long-term memory
- **Guardrails** -- Content filtering, PII protection, and prompt injection detection via Amazon Bedrock Guardrails

### Specialist Agents

| Agent | Domain | Integration |
|-------|--------|-------------|
| **Orchestrator** | Query routing and multi-turn reasoning | Delegates to specialists |
| **GameLift Specialist** | Fleet management, scaling, optimization | boto3 tools + Knowledge Base |
| **EKS Specialist** | Kubernetes cluster operations | EKS MCP Server + Knowledge Base |
| **Cost Specialist** | Deterministic spending reports, analysis, and forecasting | Owned Cost Explorer report tool + Billing MCP Server + Knowledge Base |

## Architecture

The solution uses AWS Bedrock AgentCore Runtime with embedded stdio MCP servers. All MCP servers run as subprocesses within the AgentCore container -- no external infrastructure is required for the agent backend.

![](diagrams/MultiAgent_Architecture.jpg)

### Request Flow

1. User authenticates via Amazon Cognito (JWT tokens in HttpOnly cookies)
2. User sends a natural language query through the Next.js frontend on ECS Express (Fargate + ALB)
3. Frontend invokes Bedrock AgentCore Runtime with the verified Cognito access token; AgentCore JWT authorization and runtime verification bind the request to the user
4. AgentCore routes the request to the Orchestrator agent
5. Amazon Bedrock Guardrails filter input for prompt injection, off-topic content, and PII
6. Orchestrator classifies the query and delegates to the appropriate specialist agent
7. Specialist queries its Bedrock Knowledge Base for domain-specific context (RAG)
8. Specialist invokes MCP servers or owned boto3 tools for live AWS data
9. For enabled IaC requests, the Orchestrator can route through the current model-backed
   `source_control_agent` compatibility specialist to the optional `get_iac_file` Source Control
   connector tool for authorized, read-only IaC retrieval; this is legacy exposure plumbing, not a
   fourth long-term domain
10. Read-only API calls execute against target services with least-privilege permissions
11. Response flows back through the chain to the user

### Technology Stack

| Layer | Technology |
|-------|------------|
| Frontend | Next.js, TypeScript, CopilotKit, AWS SDK v3 |
| Backend | Python 3.13, Strands Agents, Bedrock AgentCore SDK |
| AI Models | Amazon Bedrock (Claude Haiku 5.5 for orchestration, Claude Sonnet 5.5 for specialists) |
| MCP Servers | AWS Labs MCP servers (EKS, CCAPI, Cost Explorer) via stdio transport |
| Authentication | Amazon Cognito with group-based authorization |
| Infrastructure | AWS CloudFormation, ECS Express (Fargate + ALB), ECR |
| Observability | Amazon CloudWatch, AWS X-Ray, OpenTelemetry |

### Model strategy and overrides

The orchestrator uses Claude Haiku 5.5 for low-latency routing with thinking turned off (`disabled`). GameLift, EKS, and Cost specialists use Claude Sonnet 5.5 for deeper reasoning and client-side tool use; Sonnet 5.5 rejects `disabled`, so the runtime sends `between_tools`, and with that setting the model's progress updates between tool calls come back as thinking blocks. Those thinking tokens count against the specialist `max_tokens` budget and are billed as output tokens. Both models reject the `temperature` and `top_p` sampling parameters, so the runtime omits them and sends the model-specific `thinking` value each model accepts (`disabled` for Haiku 5.5, `between_tools` for Sonnet 5.5). Both roles retain prompt caching, streaming behavior, tool use, and Bedrock Guardrails.

Override the roles with `GBAW_ORCHESTRATOR_MODEL_ID` and `GBAW_SPECIALIST_MODEL_ID`. Existing deployments may continue using `GBAW_BEDROCK_MODEL_ID` and `GBAW_BEDROCK_MODEL_ID_SECONDARY`; a non-empty role-based variable takes precedence over its legacy alias, followed by the repository default. Process environment values take precedence over `ui/.env.local`. Claude Haiku 5.5 and Claude Sonnet 5.5 do not support In-Region invocation, so invoke them through their `global.` system inference profile IDs (`global.anthropic.claude-haiku-5-5` and `global.anthropic.claude-sonnet-5-5`), which work with the shipped runtime role. A bare foundation model ID works only for a model that supports In-Region invocation; a bare `anthropic.claude-*-5-5` ID is rejected with a 400. Geography profiles (`us.`, `eu.`, `au.`, `jp.`) also need the foundation model authorized in each destination Region of the profile, which the execution role does not grant, so using one requires an IAM change first. Application inference profiles over Claude Haiku 5.5 or Claude Sonnet 5.5 are not supported until the capability-aware model factory ([#421](https://github.com/aws-solutions-library-samples/guidance-for-game-backend-and-infrastructure-agentic-workflows/issues/421)): their IDs are opaque, so the runtime cannot tell which model a profile wraps and sends the earlier-generation shape, which includes `temperature`. Because the 5.5 models reject `temperature`, such a profile is rejected on every request. Use the `global.` system inference profile IDs for these models instead.

The roles are not a failover order. Botocore adaptive retries apply to both configured models, but the runtime never substitutes one role model for the other. After retries are exhausted, orchestrator failures reach the top-level request handler; specialist failures follow the existing service behavior, returning an AWS SDK/CLI fallback when configured or a generic retry message.

> **Upgrading an existing deployment:** If your `ui/.env.local` was created from an earlier example, it may pin `GBAW_ORCHESTRATOR_MODEL_ID` and `GBAW_SPECIALIST_MODEL_ID` to a previous model generation. Those pinned values take precedence over the repository defaults, so a redeploy keeps those models until you act. Delete or comment out those two lines to pick up the current defaults, or set them to the model IDs you want. The example files ship these two lines commented out so defaults come from `backend/src/config/model_settings.py`. The startup log and `scripts/deploy.sh` print the resolved model IDs; confirm they name the models you expect after redeploying.

## Cost

You are responsible for the cost of the AWS services used while running this Guidance. The cost for running this Guidance with the default settings in the US West (Oregon) Region is approximately **~$602/month** for processing approximately 10,000 agent queries per month. Of that, Claude model tokens account for ~$480/month and all other services for ~$122/month. Claude Haiku 5.5 and Claude Sonnet 5.5 per-token rates are from the AWS Price List API, us-west-2, retrieved 2026-10-09; non-model rows were priced August 2026 (see the sample cost table below).

We recommend creating a [Budget](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html) through [AWS Cost Explorer](https://aws.amazon.com/aws-cost-management/aws-cost-explorer/) to help manage costs. Prices are subject to change. For full details, refer to the pricing webpage for each AWS service used in this Guidance.

### Sample Cost Table

The following table provides a sample cost breakdown for deploying this Guidance with the default parameters in the US West (Oregon) Region (`us-west-2`) for one month, assuming approximately 10,000 agent queries (each query invokes the Haiku orchestrator and one Sonnet specialist with RAG context, ~8 model turns per query). Token costs use the default `global.*` cross-region inference model IDs at the global cross-region per-token rates from the AWS Price List API (us-west-2, retrieved 2026-10-09). The token volumes are scaled up by about 30% from the equivalent Claude 4.x workload, because Claude Haiku 5.5 and Claude Sonnet 5.5 use a newer tokenizer that counts the same text as roughly 30% more tokens. The orchestrator runs Haiku 5.5 with thinking disabled, so its output volume carries no thinking tokens. The specialist runs Sonnet 5.5 with `between_tools`, whose progress updates between tool calls come back as thinking blocks billed as output tokens. These volumes include no allowance for those blocks, so the Sonnet output volume is a lower bound; each additional million Sonnet output tokens adds $10.00. Prompt caching is enabled by default; cache writes cost 1.25× standard input (5-min TTL) for both models, while cache reads cost 0.1× standard input for Claude Haiku 5.5 and 0.05× for Claude Sonnet 5.5 (the Sonnet 5.5 cache-read rate is reduced by 50% from the prior rate). Break-even requires a cache-read share above ~22% of total cached tokens for Haiku 5.5 (R/W ratio > 0.28) and above ~21% for Sonnet 5.5 (R/W ratio > 0.26). The runtime uses the default 5-minute cache TTL. Minimum cache checkpoint: 512 tokens for both Claude Haiku 5.5 and Claude Sonnet 5.5 (a 1-hour TTL, if enabled, bills cache writes at 2× input), per the Bedrock [prompt caching](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html) guide.

| AWS service | Dimensions | Cost [USD] |
| ----------- | ------------ | ------------ |
| Amazon Bedrock (Claude Sonnet 5.5) | 104M input tokens @ $2.00/M + 26M output tokens @ $10.00/M (specialist agents, global cross-region endpoint; excludes `between_tools` thinking blocks, which bill as output tokens) | $468.00 |
| Amazon Bedrock (Claude Haiku 5.5) | 52M input tokens @ $0.10/M + 13M output tokens @ $0.50/M (orchestrator, global cross-region endpoint; thinking disabled, so output carries no thinking tokens) | $11.70 |
| Amazon ECS (Fargate) | 1 vCPU + 2 GB task. At MinTasks: 1 running 730 hrs/mo = $36.04. Autoscaling may average ~1.3 tasks under moderate load (~950 task-hrs/mo ≈ $47). [Pricing](https://aws.amazon.com/fargate/pricing/) | $36.04 |
| Amazon Bedrock Guardrails | 10K queries × 4 guarded calls/query × ≤1K input chars + ≤1K output chars = 40K input TU + 40K output TU. Each TU evaluated by: content filters ($0.15/1K) + denied topics ($0.15/1K) + PII ($0.10/1K). Total: (40,000 + 40,000) / 1,000 × ($0.15 + $0.15 + $0.10). [Pricing](https://aws.amazon.com/bedrock/pricing/) | $32.00 |
| Elastic Load Balancing (ALB) | 1 ALB @ $0.0225/hr × 730 hrs = $16.43 fixed. LCU variable: ~100K requests/mo, 1 new conn/req, 30s duration, 100 KB total request+response data/req, ≤10 listener rules, no mutual TLS. Max LCU dimension is processed bytes (~10 LCU-hrs × $0.008 = $0.08). [Pricing](https://aws.amazon.com/elasticloadbalancing/pricing/) | $16.51 |
| Amazon Bedrock AgentCore Memory | STM: ~30K new events/mo (~3 per query) @ $0.25/1K events = $7.50. LTM retrieval: 10K requests/mo @ $0.50/1K requests = $5.00 (billed even for empty results). LTM record storage: ~1K retained records (10% of queries store one user-fact record) @ $0.25/1K records/mo = $0.25. [Pricing](https://aws.amazon.com/bedrock/agentcore/pricing/) | $12.75 |
| AWS WAF | 1 WebACL ($5) + 6 rules ($6) + ~100K requests @ [$0.60/M](https://aws.amazon.com/waf/pricing/) | $11.06 |
| Amazon CloudWatch + AWS X-Ray | ~5 GB log ingestion @ $0.50/GB + metrics + X-Ray traces (1% indexing, ~10K spans) | ~$7.50 |
| Amazon Bedrock AgentCore Runtime | 10K invocations, ~30s session each. CPU billed on active consumption only (~5s active CPU @ $0.0895/vCPU-hr); memory billed for full session duration (2 GB peak × 30s @ $0.00945/GB-hr) | ~$2.84 |
| AWS CloudTrail | Management events (first trail free); associated S3 + CloudWatch Logs delivery | ~$1.00 |
| AWS KMS | 1 customer-managed key ($1/mo) + API requests | ~$1.00 |
| Amazon S3 (logs + docs + artifacts) | 5 buckets, ~5 GB standard storage + requests | ~$0.50 |
| Amazon Bedrock (Titan Text Embeddings V2) | KB ingestion (~50 doc chunks) + 10K retrieval queries @ [$0.02/M input tokens](https://aws.amazon.com/bedrock/pricing/) | ~$0.20 |
| Amazon Inspector | ECR scanning: 2 images × $0.09 initial + monthly rescans @ $0.01 | ~$0.20 |
| Amazon ECR | Image storage (~2 GB) @ $0.10/GB-month | $0.20 |
| Amazon S3 Vectors (Knowledge Bases) | 3 indexes, ~50 vectors (1024-dim), 10K queries/mo @ [$2.50/M requests](https://aws.amazon.com/s3/pricing/) + data processed | ~$0.10 |
| Amazon Cognito | 1,000 monthly active users (within free tier) | $0.00 |
| **Total** | | **~$602/month** |

> **Note:** Model token usage is the dominant cost driver (Sonnet + Haiku = $480, or ~80% of total). Claude Haiku 5.5 and Claude Sonnet 5.5 per-token rates are from the AWS Price List API (us-west-2, retrieved 2026-10-09, global cross-region inference); non-model rows were priced August 2026. The token volumes are scaled up by about 30% from the equivalent Claude 4.x workload for the newer tokenizer; the orchestrator's Haiku 5.5 output carries no thinking tokens (thinking disabled); the Sonnet 5.5 volumes include no allowance for `between_tools` thinking blocks, which bill as output tokens, so actual Sonnet cost can be higher. Actual costs depend on conversation length and specialist complexity. HTTP request volume is estimated at ~100K/month (10K agent queries × ~10 HTTP requests each for auth, polling, streaming, and static assets); ALB and WAF rows use this shared assumption. Prompt caching break-even requires a cache-read share above ~22% of cached tokens for Haiku 5.5 and above ~21% for Sonnet 5.5 — monitor `CacheReadInputTokenCount` vs `CacheWriteInputTokenCount` in CloudWatch. The runtime uses the default 5-minute cache TTL. Minimum cache checkpoint: 512 tokens for both Claude Haiku 5.5 and Claude Sonnet 5.5.

### Optional operations control plane (E1)

**E1 is a planned, read-only GameLift observation stack.** v0.1.0 ships
operations contracts and the E0 validation harness. The E1 deployment work
is tracked in [#428](https://github.com/aws-solutions-library-samples/guidance-for-game-backend-and-infrastructure-agentic-workflows/issues/428).
The default deployment incurs $0 in E1 costs.

The estimates below model the [accepted E1 design](docs/adr/0005-persist-operations-and-recover-workflows.md).
They cover API Gateway, a request-scoped Lambda (x86, 512 MB), DynamoDB
on-demand storage with point-in-time recovery, S3 observation records,
CloudWatch telemetry, and X-Ray tracing.

Incremental monthly cost in `us-west-2` (pricing as of **2026-09-21**, AWS
Price List us-west-2 rates; free-tier allowances intentionally excluded):

| Scenario | Fixed | Variable | Total [USD] |
| --- | --- | --- | --- |
| Default-disabled | $0.00 | $0.00 | **$0.00** |
| Enabled, idle (0 requests) | $1.65 | $0.00 | **$1.65** |
| Enabled, 100,000 observations | $1.84 | $3.49 | **$5.33** |

> **Note:** These E1 numbers are computed from
> [`docs/operations-cost-model.json`](docs/operations-cost-model.json), which
> records every rate, source URL, and assumption (per-request DynamoDB
> transactional write/read units, ~8 KB object/log sizes, 1.0 s billed Lambda
> duration, 4 custom metrics, and 4 alarms). A unit test
> (`backend/tests/unit/test_operations_cost_model_unit.py`) recomputes each total
> from the formulas and asserts the JSON and this table cannot drift. Variable
> cost scales linearly at ~$0.0000349 per observation request, so 1,000,000
> requests/month is ~$34.90 variable + $1.84 fixed. DynamoDB transactional
> writes dominate the variable cost; CloudWatch metrics and alarms dominate the
> fixed cost. The design calls for AWS Budgets on the stack's cost-allocation
> tag, DynamoDB per-table request limits, API stage throttling, and CloudWatch
> volume and error alarms.

## Prerequisites

### Required Tools

| Tool | Version | Installation |
|------|---------|--------------|
| AWS CLI | v2+ | [Install Guide](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) |
| Node.js | 24.x (matches CI) | [Download](https://nodejs.org/) |
| uv | 0.9+ | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| yq | v4+ | [Install Guide](https://github.com/mikefarah/yq#install) |
| jq | 1.6+ | [Install Guide](https://jqlang.github.io/jq/download/) |
| python3 | 3.8+ for deployment scripts, 3.13.9+ in the 3.13 series for backend development and contributor tests | [Download](https://www.python.org/downloads/) |
| Docker | Latest (optional) | [Install Guide](https://docs.docker.com/get-docker/) |

Python 3.13 and the AgentCore CLI are automatically installed by `uv` during setup, but `uv` does not place a `python3` on `PATH`; the deployment scripts call `python3` directly to parse AWS CLI responses, so a standalone Python 3 is required. Docker is only required for building and deploying the frontend container image; frontend deployment steps are skipped if Docker is not available.

### AWS Account Requirements

- **Bedrock Model Access**: Claude Sonnet 5.5 and Claude Haiku 5.5 enabled in your target region
- **Service Quotas**: Default quotas are sufficient for most deployments
- **IAM Permissions**: Administrator access (or equivalent) for initial deployment

<details>
<summary><strong>Minimum IAM permissions (click to expand)</strong></summary>

If you cannot use Administrator access, the deploying principal needs permissions for:

| Service | Actions Required | Purpose |
|---------|-----------------|---------|
| CloudFormation | Full stack CRUD | Deploy/update/delete all stacks |
| IAM | Create/manage roles and policies | Service roles for ECS, AgentCore, etc. |
| Amazon ECR | Repository CRUD, image push | Frontend container registry |
| Amazon ECS | Service/task management | Frontend hosting |
| Amazon Cognito | User pool CRUD | Authentication |
| Amazon Bedrock | Model access, Guardrails, Knowledge Bases, AgentCore | AI agents and safety |
| Amazon S3 | Bucket CRUD, object operations | Knowledge Base storage, CloudTrail logs |
| CloudWatch Logs | Log group CRUD, delivery management | Observability |
| AWS X-Ray | Trace read/write | Distributed tracing |
| AWS CodeBuild | Project CRUD, build execution | AgentCore Runtime deployment |
| AWS WAF | WebACL CRUD | Frontend protection |
| AWS CloudTrail | Trail CRUD | API audit logging |
| Amazon Inspector | Enable scanning | Container vulnerability scanning |
| AWS STS | GetCallerIdentity | Credential verification |

The CloudFormation templates use `CAPABILITY_NAMED_IAM` to create scoped service roles with least-privilege access.

</details>

<details>
<summary><strong>Accounts that require a role path or permissions boundary (click to expand)</strong></summary>

Some accounts only let deployers create roles under a fixed IAM path and with a required permissions boundary. Set both values in `ui/.env.local` (or the environment) before running `./deploy-all.sh` or `Deploy-GameAgent`:

```bash
GBAW_IAM_ROLE_PATH=/workloads/
GBAW_IAM_PERMISSIONS_BOUNDARY_ARN=arn:aws:iam::<account-id>:policy/<boundary-policy-name>
```

Every role the deployment creates gets that path and boundary, including the AgentCore CodeBuild role. The deployment creates that role itself and passes it to `agentcore configure`, so the starter toolkit never creates one of its own. The boundary must allow every action the runtime role is granted, or those calls fail at run time.

Choose these values before the first deployment. IAM cannot change a role's path in place, and CloudFormation cannot replace the named roles, so changing the path of an existing deployment requires a teardown first.

EKS enrollment resolves the role ARN with `iam:GetRole`, so it handles a role path. Pass `--role-arn` to skip the lookup. `aws-auth` ConfigMap entries cannot include a path, so ConfigMap-mode enrollment writes the path-free ARN. EKS access entries use the full ARN.

</details>

<details>
<summary><strong>Frontend build and network options (click to expand)</strong></summary>

The Bash deployment builds the frontend image with local Docker when it is available, and otherwise in the base stack's amd64 CodeBuild project. Set `GBAW_FRONTEND_BUILD` to choose the mode:

| Value | Behavior |
|-------|----------|
| `auto` (default) | Docker when available, otherwise CodeBuild |
| `docker` | Local Docker only; the deployment stops if Docker is unavailable |
| `codebuild` | CodeBuild, even when Docker is available (needs `zip` and `unzip`) |
| `skip` | Skips the frontend (Steps 6-8) |

`Deploy-GameAgent` picks Docker or CodeBuild the same way; `-SkipFrontend` skips the frontend.

The frontend runs in public subnets behind an internet-facing load balancer. Both deployments choose the subnets in this order:

1. `GBAW_FRONTEND_SUBNET_IDS`, a comma-separated list of public subnet IDs in at least two Availability Zones, from the environment or `ui/.env.local`
2. The default VPC in the Region
3. A small VPC with two public subnets, created as the `<project>-frontend-network` stack when the Region has no default VPC. The teardown deletes it.

Choose the subnets before the first deployment. ECS Express cannot change an existing frontend's subnet type in place ("Changing subnet types is not supported for ECS express gateway services"), so moving a deployed frontend to different subnets requires deleting the frontend stack first.

</details>

To enable Bedrock models:

1. Open the [Amazon Bedrock console](https://console.aws.amazon.com/bedrock/)
2. Navigate to **Model access**
3. Enable Anthropic Claude Sonnet 5.5 and Anthropic Claude Haiku 5.5
4. Save changes

### Windows Users

Native Windows support is provided via the PowerShell module in `scripts/powershell/`. See [scripts/powershell/README.md](scripts/powershell/README.md) for setup and usage.

```powershell
Import-Module ./scripts/powershell/GameAgent.psd1
Deploy-GameAgent -Profile <your-profile>   # Full deployment
Remove-GameAgent -Profile <your-profile>   # Full teardown
```

**Prerequisites:** PowerShell 7.0+ and AWS CLI v2. No WSL2 or Linux environment required.

## Deployment

### Full AWS Deployment

**Step 1:** Configure and verify AWS credentials (run `aws configure` separately — it's interactive):
```bash
aws configure
aws sts get-caller-identity  # Verify credentials work
```

**Step 2:** Create environment configuration and deploy:
```bash
# Create environment configuration
cp ui/.env.local.example ui/.env.local

# Select the Region for the Bash deployment
export AWS_REGION=us-west-2

# Deploy all infrastructure (8 automated steps)
./deploy-all.sh
# Optional: override AWS profile (can also be set in ui/.env.local)
# AWS_PROFILE=<your-profile> ./deploy-all.sh

# Create an admin user for the Cognito user pool
./scripts/infrastructure/add-admin-user.sh

# Run tests against the deployed stack
./test-full.sh
```

The deployment script provisions the following resources:

1. Base infrastructure (Cognito user pool, IAM roles, ECR repositories)
2. Bedrock Guardrails (content filtering, PII protection)
3. Managed prompts (Bedrock Prompt Management)
4. Account-level observability configuration (scoped; account-wide X-Ray / CloudWatch Logs changes are opt-in via `GBAW_CONFIGURE_ACCOUNT_OBSERVABILITY=true`)
5. AgentCore Runtime (backend container via CodeBuild)
6. Bedrock Knowledge Bases (GameLift, EKS, Cost documentation)
7. Frontend infrastructure (ECS Express + ALB)
8. Security infrastructure (WAF, CloudTrail, Inspector)

See [docs/DEPLOYMENT_GUIDE.md](docs/DEPLOYMENT_GUIDE.md) for detailed step-by-step deployment instructions and environment variable reference.

By default this repository's deployment scripts make no account-wide Transaction Search settings changes; they detect whether the account already supports Transaction Search and, if not, print the opt-in instruction when the AWS-reserved `aws/spans` log group already exists and the destination was read, or the one-time console or destination-toggle step when it does not (the opt-in cannot create that group). Set `GBAW_CONFIGURE_ACCOUNT_OBSERVABILITY=true` (PowerShell: `Deploy-GameAgent -ConfigureAccountObservability`) to let them configure those shared settings. Note that `agentcore launch` (which the deploy script runs in its Step 2, only on a first deploy, and Step 5b launches) performs its own Transaction Search setup independently of this opt-in: on every launch, the toolkit may make up to three shared changes, each also when its own read fails — it may add a `TransactionSearchXRayAccess` resource policy (whenever no policy already has that exact name, even when this opt-in's own policy already grants access), switch the account trace segment destination to `CloudWatchLogs`, and set the `Default` X-Ray indexing rule to 1% sampling. The deployment predicts these changes before every launch and warns about them, and a fail-closed stop switch (`GBAW_STOP_ON_ACCOUNT_OBSERVABILITY_CHANGE=true`, PowerShell `-StopOnAccountObservabilityChange`) can halt the deploy before `agentcore launch` makes any of these changes. The residual is that, without the stop switch, the toolkit still performs this setup during `agentcore launch`; it exposes no flag to skip only that step. See [Account-wide Observability](docs/DEPLOYMENT_GUIDE.md#account-wide-observability-scoped-and-opt-in).

## Local Development

From a clean checkout on macOS or Linux, use Node.js 24.x and uv. The
following commands install the locked dependencies and run the repository
script, backend, and frontend unit tests. These suites run without an AWS
deployment or running services. Activating the backend environment puts its
Python 3.13 interpreter on `PATH` for the repository script tests.

```bash
(cd backend && uv sync --locked)
source backend/.venv/bin/activate
(cd ui && npm ci)
./test-unit.sh
```

For local chat, configure AWS credentials with access to Bedrock and the
provider APIs you intend to query. From the repository root, create the
local settings file on first setup.

```bash
test -f ui/.env.local || cp ui/.env.local.example ui/.env.local
```

Set `AWS_PROFILE` and `AWS_REGION` in `ui/.env.local` for your local
session. With ports 8080 and 3000 free, start both services and check them.

```bash
./dev-start.sh
curl --fail http://127.0.0.1:8080/ping
curl --fail http://127.0.0.1:3000/api/health
```

Open `http://127.0.0.1:3000` to chat. The health endpoints check that the
servers respond. A chat request also exercises your AWS credentials and model
access. Run `./dev-stop.sh` from the repository root to stop the local services.

### Backend Only

After installing dependencies and configuring the local profile, run the
backend on loopback with the same process-scoped local identity settings as
the Bash development launcher.

```bash
cd backend
GBAW_HOSTED_RUNTIME=false GBAW_ALLOW_LOCAL_IDENTITY_BYPASS=true uv run python src/agentcore_main.py
```

### Frontend Only

```bash
cd ui
npm ci
npm run dev
```

The dev server listens on `127.0.0.1:3000` only. To reach it from another device, use an SSH local port forward rather than binding it to all interfaces.

## Usage

Once the application is running (locally or deployed), interact with the AI assistant through the chat interface.

### GameLift Management

```
"Show me my GameLift fleets"
"How is my production fleet performing?"
"What scaling configuration does my fleet use?"
```

### EKS/Kubernetes Operations

```
"List my EKS clusters"
"Show me failing pods in the default namespace"
"What's the status of my game-agones-cluster?"
```

### Cost Analysis

```
"What's my current AWS spending?"
"How much am I spending on GameLift vs EKS?"
"Show me cost optimization opportunities"
```

### Inline Charts

When the answer is quantitative — a change over time or a comparison across fleets/regions — the agent renders a chart inline in the chat (line, grouped bar, or stacked area) alongside a one-line text reading of what it shows. Charts follow the app's light/dark theme and include an accessible data-table fallback. This is a rendering capability only; no new IAM permissions are required. See [docs/CHART_CONTRACT.md](docs/CHART_CONTRACT.md) for the response contract and examples.

### Authentication

- **Local development.** The example enables `NEXT_PUBLIC_SKIP_AUTH=true` for the development frontend. The Bash launcher also sets `GBAW_HOSTED_RUNTIME=false` and `GBAW_ALLOW_LOCAL_IDENTITY_BYPASS=true` for its loopback backend.
- **Production mode** (`NEXT_PUBLIC_SKIP_AUTH=false`): Cognito authentication enforced; users must be in the `admin` or `users` group

## MCP Integration

All three MCP servers use stdio transport exclusively. They run as embedded subprocesses within the AgentCore Runtime container.

| MCP Server | Purpose | Specialist |
|------------|---------|------------|
| `awslabs.eks-mcp-server` | Kubernetes cluster management | EKS Specialist |
| `awslabs.aws-api-mcp-server` | AWS CLI bridge for resource discovery (e.g. `aws eks list-clusters`) | EKS Specialist |
| `awslabs.billing-cost-management-mcp-server` | Cost forecasting and optimization analysis | Cost Specialist |

MCP clients are created through a thread-safe factory (`utils/mcp_client_factory.py`) with automatic retry and fallback to boto3 when MCP servers are unavailable.

Actual cost totals and service breakdowns use the owned `get_cost_report` tool
instead of the general MCP query tool. One logical, grouped Cost Explorer query
is aggregated with `Decimal`, validated, rendered deterministically, and cached
by report ID for follow-up calculations. The report guarantees consistency with
the stated Cost Explorer snapshot; an `estimated` report can still be revised by
AWS as open-period billing data is finalized. Historical cost-and-usage
operations from the general Billing MCP tool are blocked from bypassing the
validated report path; forecast and optimization operations remain available.
Forecast figures are not validated, so a question the orchestrator recognizes
as a forecast (for example, one that says "forecast", "predict", or "next
month") gets fixed, non-numeric cost guidance that says the assistant does not
show numeric cost forecasts. A historical report built during that turn is
shown only when the question names its period, such as "last
month", "month to date", or a past month with its year ("July 2026"); reports
for any other period are dropped. A question that asks how to lower or optimize
cost, such as "How do I reduce data transfer costs?", is answered the same way
with the general cost guidance, unless the rest of the question still mentions
cost, for example by also asking what was spent. Those questions keep their report.

### Enrolling EKS Clusters

To enable full Kubernetes API access (pods, deployments, services), enroll your EKS clusters:

```bash
cd infrastructure/kubernetes

# Basic enrollment
./enroll-cluster.sh my-cluster us-west-2

# Use a Kubernetes administrator role when the active identity cannot apply RBAC
./enroll-cluster.sh my-cluster us-west-2 \
  --kube-role-arn arn:aws:iam::123456789012:role/eks-admin

# With audit logging
./enroll-cluster.sh my-cluster us-west-2 --enable-audit-logs

# Deregister a cluster (pass the same administrator role when applicable)
./deregister-cluster.sh my-cluster us-west-2
```

Enrollment detects the cluster authentication mode. It uses EKS access entries for `API` and `API_AND_CONFIG_MAP` clusters and `aws-auth` for legacy `CONFIG_MAP` clusters. Both paths install the same read-only Kubernetes RBAC; secrets and mutating verbs are excluded. Enrollment requires a Kubernetes identity that can apply the monitoring ClusterRole and ClusterRoleBinding.

## Testing

The project includes unit, integration, end-to-end, and AI evaluation tests.

### Quick Start

Complete the [local development setup](#local-development) first. In a new
shell, run `source backend/.venv/bin/activate` from the repository root.

```bash
# Unit tests only (no deployment or running services needed)
./test-unit.sh

# Full smart test suite (auto-detects deployment status)
./test-full.sh
```

### Test Categories

| Command | Description | Requirements |
|---------|-------------|--------------|
| `./test-unit.sh` | Repository script, backend, and frontend unit tests | Activated backend environment and UI dependencies installed with `npm ci` |
| `./test-local.sh` | Unit tests plus the `@localhost` Playwright UI specs | Playwright browsers, and `ui/.env.local` (from `scripts/dev/start.sh` or `ui/.env.local.example`) or `NEXT_PUBLIC_SKIP_AUTH=true`; reuses or starts the local frontend, no backend needed |
| `./test-cloud.sh` | Cloud integration tests | Deployed stack |
| `./test-e2e.sh` | End-to-end browser tests | Running services |
| `./test-ai-evals.sh` | AI behavior evaluation | Deployed stack + short-lived Cognito access token |
| `./test-stress.sh` | Performance and load tests | Deployed stack |
| `./test-memory.sh` | Memory subsystem tests | Deployed stack |

### Backend Tests (pytest)

```bash
cd backend
pytest -m unit              # Fast unit tests (mocked)
pytest -m integration       # Integration tests (real services)
pytest -m cloud             # Cloud-only tests (requires deployment)
pytest -m ai_eval           # AI evaluation tests
```

### Frontend Tests

```bash
cd ui
npm test                    # Jest unit tests
npm run test:coverage       # Coverage report
npm run test:e2e            # Playwright E2E tests
npm run test:e2e:smoke      # Smoke tests only
```

## Monitoring and Observability

The solution integrates with Amazon CloudWatch and AWS X-Ray for monitoring and distributed tracing. Tracing covers the AgentCore runtime. The Next.js frontend writes logs to CloudWatch but exports no traces.

- **CloudWatch Logs**: The AgentCore runtime and the Next.js frontend write plain-text log lines to stdout, which land in CloudWatch Logs; only the AgentCore SDK's own request records are JSON. Deployment sets 14-day retention on the runtime, ADOT, frontend, and AgentCore Memory log groups when they have none, and keeps any existing policy. The CloudTrail log group and the optional source-control connector's audit log group keep 90 days by default
- **AWS X-Ray**: Distributed tracing for each request inside the AgentCore runtime, covering the orchestrator, the specialist agents, and their model and tool calls
- **OpenTelemetry**: The AgentCore runtime exports traces and metrics through ADOT (AWS Distro for OpenTelemetry); the frontend has no OpenTelemetry instrumentation

```bash
# View runtime logs
aws logs tail /aws/bedrock-agentcore/runtimes/gameagentruntime-<ID>-DEFAULT --follow

# Find the frontend log group; ECS Express adds a generated suffix to its name
aws logs describe-log-groups --log-group-name-prefix /aws/ecs/default/game-agent-frontend --query 'logGroups[].logGroupName'

# View frontend logs
aws logs tail /aws/ecs/default/game-agent-frontend-<SUFFIX> --follow
```

X-Ray traces are available in the AWS Console under CloudWatch > Gen AI Observability > AgentCore.

## Project Structure

```
sample-game-backend-agentic-workflows/
├── backend/                        # Python AgentCore Runtime backend
│   ├── src/
│   │   ├── agents/                 # Orchestrator and specialist agents
│   │   ├── connector/              # Optional read-only Source Control connector/tool
│   │   ├── config/                 # Configuration (settings.py)
│   │   ├── models/                 # AI model configurations
│   │   ├── utils/                  # MCP client factory, logging, timing
│   │   └── agentcore_main.py       # AgentCore Runtime entrypoint
│   └── tests/                      # Unit, integration, and AI evaluation tests
├── ui/                             # Next.js frontend
│   ├── src/
│   │   ├── components/             # React components (Chat)
│   │   ├── pages/                  # Next.js pages and API routes
│   │   └── lib/                    # Utility libraries
│   └── __tests__/                  # Frontend tests
├── infrastructure/                 # CloudFormation templates and Kubernetes scripts
│   ├── cloudformation/             # IaC deployment templates
│   └── kubernetes/                 # EKS cluster enrollment scripts
├── scripts/                        # Deployment and development automation
│   ├── deploy.sh                   # Main deployment logic
│   ├── teardown.sh                 # Main teardown logic
│   ├── powershell/                 # PowerShell module for Windows (Deploy-GameAgent, etc.)
│   ├── dev/                        # Development environment scripts
│   ├── test/                       # Testing automation
│   └── infrastructure/             # Infrastructure utilities
├── docs/                           # Additional documentation
│   ├── ARCHITECTURE.md             # Detailed architecture documentation
│   ├── SOURCE_CONTROL_CONNECTOR.md # Optional read-only connector deep-dive
│   ├── DEPLOYMENT_GUIDE.md         # Step-by-step deployment guide
│   ├── SECURITY.md                 # Security controls and compliance
│   ├── THREAT_MODEL.md             # STRIDE threat analysis
│   └── DEPENDENCY_MATRIX.md        # Dependency versions and pinning rationale
├── deploy-all.sh                   # Full AWS deployment (wrapper)
├── teardown-all.sh                 # Full AWS teardown (wrapper)
├── dev-start.sh                    # Start local development
├── dev-stop.sh                     # Stop local development
├── test-full.sh                    # Run all tests (auto-detects mode)
└── test-unit.sh                    # Run unit tests
```

Root-level shell scripts are convenience wrappers that delegate to the corresponding scripts in `scripts/`.

## Security

> **📖 Full documentation:** [SECURITY.md](SECURITY.md) (encryption, data protection, trust boundaries, patching) | [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) (STRIDE threat analysis with attack trees)

This solution implements defense-in-depth security controls across all layers:

| Layer | Controls |
|-------|----------|
| **Authentication** | Amazon Cognito with JWT tokens, group-based authorization, admin-only user creation |
| **Transport** | TLS 1.2+ enforced on all connections (AWS-managed certificates) |
| **Encryption** | AES-256 encryption at rest for all data (S3, CloudWatch, AgentCore Memory) |
| **Authorization** | IAM least-privilege policies with read-only access to target AWS services; the optional Source Control Connector reads its provider with a provider-scoped read-only token instead of IAM |
| **AI Safety** | Amazon Bedrock Guardrails for content filtering, PII anonymization, and prompt injection detection |
| **Input Validation** | Prompt sanitization, injection pattern detection, sensitive data redaction ([utils/security.py](backend/src/utils/security.py)) |
| **Audit** | CloudTrail logging for all AWS API calls, CloudWatch for application activity |
| **Vulnerability Scanning** | AWS Inspector for container images, Dependabot for dependency updates |
| **No Static Credentials** | AWS service-to-service authentication uses IAM roles with automatically rotated temporary credentials. The one exception is opt-in: the [Source Control Connector](docs/SOURCE_CONTROL_CONNECTOR.md) reads an operator-managed, read-only provider token from Secrets Manager, which the operator rotates and revokes |

## Cleanup

Before running `./teardown-all.sh`, confirm the account and the configured
profile Region match the deployment. The v0.1.0 Bash teardown can select a
different Region from deployment and report success after partial cleanup.
Follow the [deployment guide's teardown checks](docs/DEPLOYMENT_GUIDE.md#teardown).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines on reporting bugs, suggesting features, and submitting pull requests.

## Releases

Milestone releases are annotated tags published by the manually dispatched
[`.github/workflows/release.yml`](.github/workflows/release.yml) workflow. A
release records an exact accepted `main` source state and never deploys to AWS.

The "immutable milestone" guarantee — once published, a release's assets and
its Git tag cannot be moved, altered, or reused (the title and notes stay
editable; while the release exists its tag cannot be deleted, and deleting the
release makes the tag deletable but its name still cannot be reused) — holds
only once two repository settings are enabled: GitHub's **immutable-releases**
setting and a **`v*` tag ruleset**. The workflow cannot read the
immutable-releases setting ahead of time with its `GITHUB_TOKEN`, so it is
enforced after publish: the run reads the release back and fails unless GitHub
reports the release as `immutable`.
See [docs/RELEASING.md](docs/RELEASING.md) for the release policy,
evidence-comment format, attached artifacts, the before-first-run checklist, and
rollback guidance.

Build-provenance attestation is deferred, consistent with the no-AWS-credentials
design: the workflow holds no `id-token` or `attestations` permission, and the
attached SBOMs plus the `SHA256SUMS` manifest are the stated supply-chain
boundary. When the immutable-releases setting is enabled, creating an immutable
release makes GitHub generate a release attestation automatically. A dedicated,
workflow-signed provenance attestation is tracked in
[#613](https://github.com/aws-solutions-library-samples/guidance-for-game-backend-and-infrastructure-agentic-workflows/issues/613).

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.

## Notices

Customers are responsible for making their own independent assessment of the information in this Guidance. This Guidance: (a) is for informational purposes only, (b) represents AWS current product offerings and practices, which are subject to change without notice, and (c) does not create any commitments or assurances from AWS and its affiliates, suppliers or licensors. AWS products or services are provided "as is" without warranties, representations, or conditions of any kind, whether express or implied. AWS responsibilities and liabilities to its customers are controlled by AWS agreements, and this Guidance is not part of, nor does it modify, any agreement between AWS and its customers.
