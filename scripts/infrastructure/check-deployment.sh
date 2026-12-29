#!/bin/bash

# Game Agent - Deployment Detection Utility
# Checks if stacks are deployed and returns deployment info

set -e

# Colors
GREEN='\033[0;32m'
RED='\033[0;31m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m'

AGENTCORE_CONFIG="${GBAW_AGENTCORE_CONFIG_FILE:-backend/.bedrock_agentcore.yaml}"

# Same Region selection as scripts/deploy.sh and scripts/teardown.sh: an exported
# AWS_REGION, otherwise us-west-2 (#890). AWS_DEFAULT_REGION and the profile's
# Region are not read, because deploy.sh does not read them either.
AWS_REGION="${AWS_REGION:-us-west-2}"
REGION_PATTERN='^[a-z]{2,4}(-[a-z]+)+-[0-9]{1,2}$'
if [[ ! "$AWS_REGION" =~ $REGION_PATTERN ]]; then
    echo "ERROR: invalid AWS_REGION: $AWS_REGION" >&2
    exit 2
fi
# Every call below passes --region; the export also covers any call added later.
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION"

# Resolve AWS profile from environment or ui/.env.local (same as backend settings.py)
if [ -z "$AWS_PROFILE" ]; then
    ENV_LOCAL="ui/.env.local"
    if [ -f "$ENV_LOCAL" ]; then
        AWS_PROFILE=$(grep -E '^AWS_PROFILE=' "$ENV_LOCAL" | cut -d'=' -f2 | tr -d '[:space:]')
    fi
fi
AWS_PROFILE_FLAG=()
if [ -n "$AWS_PROFILE" ]; then
    AWS_PROFILE_FLAG=(--profile "$AWS_PROFILE")
fi

# Function to check if deployment exists
check_deployment() {
    # Check if AgentCore config exists
    if [ ! -f "$AGENTCORE_CONFIG" ]; then
        return 1
    fi

    # Extract runtime ID from AgentCore config
    RUNTIME_ID=$(yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_id' "$AGENTCORE_CONFIG" 2>/dev/null)
    if [ -z "$RUNTIME_ID" ] || [ "$RUNTIME_ID" = "null" ]; then
        return 1
    fi

    # Verify runtime exists in AWS
    if ! aws bedrock-agentcore-control get-agent-runtime \
        --agent-runtime-id "$RUNTIME_ID" \
        --region "$AWS_REGION" "${AWS_PROFILE_FLAG[@]}" >/dev/null 2>&1; then
        return 1
    fi

    return 0
}

# Explain a missing deployment on stderr (#890). A runtime ARN in the local
# AgentCore config that names another Region points at the Region to export;
# otherwise the AWS call itself may have failed (profile, credentials, access).
explain_missing_deployment() {
    local config_region=""
    if [ -f "$AGENTCORE_CONFIG" ]; then
        config_region=$(yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_arn' "$AGENTCORE_CONFIG" 2>/dev/null | cut -d: -f4)
    fi
    if [[ "$config_region" =~ $REGION_PATTERN ]] && [ "$config_region" != "$AWS_REGION" ]; then
        echo "The AgentCore config was deployed to Region ${config_region}; export AWS_REGION=${config_region} and retry." >&2
    else
        echo "If the deployment is in Region ${AWS_REGION}, check AWS_PROFILE and credentials: the AWS call may have failed." >&2
    fi
}

# Function to get deployment URLs
get_deployment_urls() {
    if [ ! -f "$AGENTCORE_CONFIG" ]; then
        echo "ERROR: No AgentCore config found"
        return 1
    fi

    # Get runtime info from AgentCore config
    RUNTIME_ARN=$(yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_arn' "$AGENTCORE_CONFIG" 2>/dev/null)
    RUNTIME_ID=$(yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_id' "$AGENTCORE_CONFIG" 2>/dev/null)

    # Get frontend URL from CloudFormation
    FRONTEND_URL=$(aws cloudformation describe-stacks \
        --stack-name game-agent-frontend \
        --region "$AWS_REGION" "${AWS_PROFILE_FLAG[@]}" \
        --query 'Stacks[0].Outputs[?OutputKey==`ServiceUrl`].OutputValue' \
        --output text 2>/dev/null || echo "")

    if [ -n "$FRONTEND_URL" ]; then
        # ServiceUrl may be a bare host or already include https:// (#641); use one scheme.
        FRONTEND_URL="${FRONTEND_URL#https://}"
        FRONTEND_URL="${FRONTEND_URL#http://}"
        FRONTEND_URL="https://${FRONTEND_URL%/}"
    fi

    echo "FRONTEND_URL=$FRONTEND_URL"
    echo "RUNTIME_ARN=$RUNTIME_ARN"
    echo "RUNTIME_ID=$RUNTIME_ID"
    echo "DEPLOYED=true"
}

# Main logic
case "${1:-check}" in
    "check")
        if check_deployment; then
            echo -e "${GREEN}✅ Deployment detected${NC}"
            exit 0
        else
            echo -e "${RED}❌ No deployment found in Region ${AWS_REGION}${NC}"
            explain_missing_deployment
            exit 1
        fi
        ;;
    "urls")
        if check_deployment; then
            get_deployment_urls
        else
            echo "DEPLOYED=false"
            echo "No deployment found in Region ${AWS_REGION}" >&2
            explain_missing_deployment
            exit 1
        fi
        ;;
    "status")
        if check_deployment; then
            echo -e "${GREEN}✅ Stack Status: DEPLOYED${NC}"

            # Get URLs
            eval $(get_deployment_urls)

            echo -e "${BLUE}🌐 Frontend: $FRONTEND_URL${NC}"
            echo -e "${BLUE}🤖 Runtime: $RUNTIME_ID${NC}"
            echo -e "${BLUE}🌍 Region: $AWS_REGION${NC}"
        else
            echo -e "${RED}❌ Stack Status: NOT DEPLOYED in Region ${AWS_REGION}${NC}"
            explain_missing_deployment
            echo -e "${YELLOW}💡 Run ./deploy-all.sh to deploy${NC}"
        fi
        ;;
    *)
        echo "Usage: $0 [check|urls|status]"
        echo "  check  - Exit 0 if deployed, 1 if not"
        echo "  urls   - Output deployment URLs as env vars"
        echo "  status - Human-readable deployment status"
        exit 1
        ;;
esac
