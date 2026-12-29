#!/usr/bin/env bash
# Game Agent - Deployment Validation Script
# Verifies that all deployed resources are healthy and accessible
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_NAME="game-agent"

# Same Region selection as scripts/deploy.sh and scripts/teardown.sh: an exported
# AWS_REGION, otherwise us-west-2 (#890). The profile's configured Region is not
# read, because deploy.sh ignores it; reading it here validated a Region the
# deployment never used. The default also keeps `set -u` from aborting.
AWS_REGION="${AWS_REGION:-us-west-2}"
if [[ ! "$AWS_REGION" =~ ^[a-z]{2,4}(-[a-z]+)+-[0-9]{1,2}$ ]]; then
    echo "ERROR: invalid AWS_REGION: $AWS_REGION" >&2
    exit 2
fi
# Export the Region for every AWS call, including the ones without --region. The
# AWS CLI reads AWS_DEFAULT_REGION (and AWS CLI v2 also AWS_REGION) before the
# profile's Region, so this keeps the profile or an exported AWS_DEFAULT_REGION
# from sending some checks to another Region.
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION"

# Resolve AWS profile from environment or ui/.env.local (matches scripts/deploy.sh).
# An explicitly set AWS_PROFILE always wins; otherwise fall back to ui/.env.local.
if [ -z "${AWS_PROFILE:-}" ] && [ -f "$SCRIPT_DIR/ui/.env.local" ]; then
    _profile=$(grep '^AWS_PROFILE=' "$SCRIPT_DIR/ui/.env.local" | cut -d= -f2 | tr -d '[:space:]')
    [ -n "$_profile" ] && export AWS_PROFILE="$_profile"
fi

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

PASS=0
FAIL=0
WARN=0

check() {
    local desc="$1"
    shift
    if "$@" > /dev/null 2>&1; then
        echo -e "  ${GREEN}PASS${NC} $desc"
        PASS=$((PASS + 1))
    else
        echo -e "  ${RED}FAIL${NC} $desc"
        FAIL=$((FAIL + 1))
    fi
}

warn_check() {
    local desc="$1"
    shift
    if "$@" > /dev/null 2>&1; then
        echo -e "  ${GREEN}PASS${NC} $desc"
        PASS=$((PASS + 1))
    else
        echo -e "  ${YELLOW}WARN${NC} $desc"
        WARN=$((WARN + 1))
    fi
}

echo "============================================"
echo "  Game Agent - Deployment Validation"
echo "  Region: ${AWS_REGION}"
echo "============================================"
echo ""

# --- CloudFormation Stacks ---
echo "CloudFormation Stacks:"
for stack in "${PROJECT_NAME}-infrastructure" "${PROJECT_NAME}-guardrails" "${PROJECT_NAME}-frontend" "${PROJECT_NAME}-security"; do
    check "Stack ${stack}" aws cloudformation describe-stacks --stack-name "$stack" --query "Stacks[0].StackStatus" --output text
done

for kb in gamelift eks cost; do
    check "Stack ${PROJECT_NAME}-kb-${kb}" aws cloudformation describe-stacks --stack-name "${PROJECT_NAME}-kb-${kb}" --query "Stacks[0].StackStatus" --output text
done
echo ""

# --- AgentCore Runtime ---
echo "AgentCore Runtime:"
if [ -f backend/.bedrock_agentcore.yaml ]; then
    RUNTIME_ID=$(yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_id' backend/.bedrock_agentcore.yaml 2>/dev/null || echo "")
    if [ -n "$RUNTIME_ID" ]; then
        check "Runtime registered (${RUNTIME_ID})" test -n "$RUNTIME_ID"
        # get-agent-runtime lives on bedrock-agentcore-CONTROL, not bedrock-agentcore
        # (the latter has no such operation, so the check always WARNed even when
        # the runtime was READY).
        warn_check "Runtime reachable" aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$RUNTIME_ID" --region "$AWS_REGION" --query "status" --output text
    else
        echo -e "  ${RED}FAIL${NC} Runtime ID not found in .bedrock_agentcore.yaml"
        FAIL=$((FAIL + 1))
    fi
else
    echo -e "  ${RED}FAIL${NC} .bedrock_agentcore.yaml not found"
    FAIL=$((FAIL + 1))
fi
echo ""

# --- ADOT Exporter Observability (issue #420) ---
# Non-blocking: surfaces transient cold-start exporter auth blips (known,
# platform-owned) as a WARN, and escalates a persistent pattern to a FAIL via the
# detection script's exit code. Read-only; never mutates or suppresses.
#
# Exit-code contract with check-exporter-auth.sh:
#   0 -> clean OR transient cold-start  -> PASS (message says OK/WARN detail)
#   1 -> persistent regression          -> FAIL (blocking)
#   2 -> unavailable (query could NOT    -> WARN (non-blocking): the check itself
#        run: bad profile / AccessDenied      could not run, so exporter health is
#        / throttle / bad query / missing      UNKNOWN. Deliberately NOT a clean
#        log group)                            PASS — that would be fail-open.
echo "ADOT Exporter Observability:"
_RID=""
if [ -f backend/.bedrock_agentcore.yaml ] && command -v yq >/dev/null 2>&1; then
    _RID=$(yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_id' backend/.bedrock_agentcore.yaml 2>/dev/null || echo "")
fi
if [ -n "$_RID" ] && [ "$_RID" != "null" ]; then
    set +e
    _EXPORTER_MSG=$(AWS_REGION="$AWS_REGION" "$SCRIPT_DIR/scripts/infrastructure/check-exporter-auth.sh" --runtime-id "$_RID" --lookback-hours 24 2>/dev/null)
    _EXPORTER_RC=$?
    set -e
    case "$_EXPORTER_RC" in
        0)
            echo -e "  ${GREEN}PASS${NC} ${_EXPORTER_MSG}"
            PASS=$((PASS + 1))
            ;;
        2)
            # The check could not run — surface UNKNOWN as a non-blocking WARN,
            # never a clean PASS.
            echo -e "  ${YELLOW}WARN${NC} ${_EXPORTER_MSG:-exporter auth check could not run (status unknown)}"
            WARN=$((WARN + 1))
            ;;
        *)
            echo -e "  ${RED}FAIL${NC} ${_EXPORTER_MSG:-exporter auth check reported a persistent failure pattern}"
            FAIL=$((FAIL + 1))
            ;;
    esac
else
    echo -e "  ${YELLOW}WARN${NC} Runtime id unavailable; skipped exporter auth check"
    WARN=$((WARN + 1))
fi
echo ""

# --- Frontend (ECS Express) ---
echo "Frontend (ECS Express):"
FRONTEND_URL=$(aws cloudformation describe-stacks --stack-name "${PROJECT_NAME}-frontend" --region "$AWS_REGION" --query 'Stacks[0].Outputs[?OutputKey==`ServiceUrl`].OutputValue' --output text 2>/dev/null || echo "")
if [ -n "$FRONTEND_URL" ] && [ "$FRONTEND_URL" != "None" ]; then
    check "ECS Express service exists" test -n "$FRONTEND_URL"
    # ServiceUrl may be a bare host or already include https:// (#641); use one scheme.
    FRONTEND_URL="${FRONTEND_URL#https://}"
    FRONTEND_URL="${FRONTEND_URL#http://}"
    FRONTEND_URL="https://${FRONTEND_URL%/}"
    warn_check "Health endpoint" curl -sf "${FRONTEND_URL}/api/health"
else
    echo -e "  ${RED}FAIL${NC} ECS Express frontend service not found"
    FAIL=$((FAIL + 1))
fi
echo ""

# --- Knowledge Bases ---
echo "Knowledge Bases:"
if [ -f backend/.env.local ]; then
    for kb_var in GBAW_GAMELIFT_KB_ID GBAW_EKS_KB_ID GBAW_COST_KB_ID; do
        KB_ID=$(grep "^${kb_var}=" backend/.env.local 2>/dev/null | cut -d'=' -f2 || echo "")
        if [ -n "$KB_ID" ]; then
            check "KB ${kb_var} configured (${KB_ID})" test -n "$KB_ID"
        else
            echo -e "  ${YELLOW}WARN${NC} ${kb_var} not configured"
            WARN=$((WARN + 1))
        fi
    done
else
    echo -e "  ${YELLOW}WARN${NC} backend/.env.local not found (KB IDs not configured)"
    WARN=$((WARN + 1))
fi
echo ""

# --- Cognito ---
echo "Cognito:"
USER_POOL_ID=$(aws cloudformation describe-stacks --stack-name "${PROJECT_NAME}-infrastructure" --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" --output text 2>/dev/null || echo "")
if [ -n "$USER_POOL_ID" ]; then
    check "User Pool exists (${USER_POOL_ID})" aws cognito-idp describe-user-pool --user-pool-id "$USER_POOL_ID" --query "UserPool.Status" --output text
else
    echo -e "  ${RED}FAIL${NC} User Pool not found"
    FAIL=$((FAIL + 1))
fi
echo ""

# --- Guardrails ---
echo "Bedrock Guardrails:"
GUARDRAIL_ID=$(aws cloudformation describe-stacks --stack-name "${PROJECT_NAME}-guardrails" --query "Stacks[0].Outputs[?OutputKey=='GuardrailId'].OutputValue" --output text 2>/dev/null || echo "")
if [ -n "$GUARDRAIL_ID" ]; then
    check "Guardrail exists (${GUARDRAIL_ID})" aws bedrock get-guardrail --guardrail-identifier "$GUARDRAIL_ID" --query "status" --output text
else
    echo -e "  ${YELLOW}WARN${NC} Guardrail not found"
    WARN=$((WARN + 1))
fi
echo ""

# --- Summary ---
echo "============================================"
echo -e "  Results: ${GREEN}${PASS} passed${NC}, ${RED}${FAIL} failed${NC}, ${YELLOW}${WARN} warnings${NC}"
echo "============================================"

if [ "$FAIL" -gt 0 ]; then
    echo "Checks ran in Region ${AWS_REGION}. If you deployed elsewhere, export that AWS_REGION and retry." >&2
    exit 1
fi
