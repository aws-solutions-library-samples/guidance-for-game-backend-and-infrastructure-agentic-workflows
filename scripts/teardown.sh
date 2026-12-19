#!/bin/bash
# Game Agent - Complete Teardown

# Change to project root directory
cd "$(dirname "$0")/.."

set -e
set -o pipefail  # fail if any command in a pipe fails (not just the last)

PROJECT_NAME="game-agent"

# Read AWS_PROFILE from ui/.env.local if not already set
if [ -z "$AWS_PROFILE" ] && [ -f "ui/.env.local" ]; then
    _profile=$(grep '^AWS_PROFILE=' "ui/.env.local" | cut -d= -f2 | tr -d '[:space:]')
    [ -n "$_profile" ] && export AWS_PROFILE="$_profile"
fi

echo "🗑️  Game Agent - Complete Teardown"
echo "========================================="

# Prerequisite checks
if ! command -v jq &> /dev/null; then
    echo "⚠️  jq not found, attempting to install..."
    if [[ "$OSTYPE" == "darwin"* ]] && command -v brew &> /dev/null; then
        brew install jq
    elif command -v apt-get &> /dev/null; then
        sudo apt-get install -y jq
    else
        echo "❌ Could not auto-install jq. Install manually: https://jqlang.github.io/jq/download/"
        exit 1
    fi
    echo "   ✅ jq installed"
fi

# Region selection is deliberately the same expression scripts/deploy.sh uses, so
# a teardown always targets the Region a deploy with the same environment went to.
# deploy.sh honors an exported AWS_REGION and otherwise defaults straight to
# us-west-2: it reads neither AWS_DEFAULT_REGION nor the profile's configured
# Region, so neither does this script. `aws configure get region` is not consulted
# here - it sees only the config file, and it was what overwrote an exported
# AWS_REGION (#854). scripts/test/test_teardown_region_and_summary.py runs both
# scripts' selectors over the same environments and fails if they ever disagree.
# Issue #862 proposes aligning both on AWS_REGION, then AWS_DEFAULT_REGION, then
# the profile's Region, then us-west-2; that changes deploy's behavior too, so it
# is not done here.
AWS_REGION="${AWS_REGION:-us-west-2}"
AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)

echo "📋 Tearing down from AWS Account: $AWS_ACCOUNT_ID"
echo "📋 Region: $AWS_REGION"
echo ""

# The deployment state records the Region its AgentCore resources live in, and
# Step 4 deletes those from the state file whatever $AWS_REGION is. A Region that
# disagrees with the state would therefore tear down a mixture of two Regions and
# leave the recorded deployment's stacks running (#854). Stop before any deletion.
AGENTCORE_STATE_FILE="backend/.bedrock_agentcore.yaml"
DEPLOYMENT_STATE_FOUND=false
if [ -f "$AGENTCORE_STATE_FILE" ]; then
    DEPLOYMENT_STATE_FOUND=true
    if ! command -v yq &> /dev/null; then
        echo "❌ yq not found, and it is required to read $AGENTCORE_STATE_FILE"
        echo "   Install: https://github.com/mikefarah/yq#install"
        exit 1
    fi
    # `|| echo ""` used to turn a yq parse or read error into an empty Region, so
    # the mismatch check below passed and deletions began against a state file the
    # script could not read; Step 4 then failed on the same file afterwards. Check
    # the exit status and stop here, before anything is deleted. yq's own message
    # is left on stderr for the operator.
    if ! STATE_RUNTIME_ARN=$(yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_arn' "$AGENTCORE_STATE_FILE"); then
        echo "❌ Could not read $AGENTCORE_STATE_FILE - nothing was deleted"
        echo "   The file records the Region and the AgentCore resources of the"
        echo "   deployment, so a teardown cannot safely start without it."
        echo "   Fix or remove the file, then re-run."
        exit 1
    fi
    STATE_REGION=$(echo "$STATE_RUNTIME_ARN" | awk -F: '/^arn:/ { print $4 }')
    if [ -n "$STATE_REGION" ] && [ "$STATE_REGION" != "$AWS_REGION" ]; then
        echo "❌ Region mismatch - nothing was deleted"
        echo "   $AGENTCORE_STATE_FILE records a deployment in $STATE_REGION"
        echo "   This teardown resolved $AWS_REGION"
        echo ""
        echo "   Tearing down $AWS_REGION would delete the AgentCore resources named"
        echo "   in the state file and leave the $STATE_REGION stacks deployed."
        echo ""
        echo "   Re-run against the deployed Region:"
        echo "     AWS_REGION=$STATE_REGION bash scripts/teardown.sh"
        exit 1
    fi
fi

# Check for --yes flag
AUTO_CONFIRM=false
if [ "$1" == "--yes" ] || [ "$1" == "-y" ]; then
    AUTO_CONFIRM=true
    echo "⚠️  WARNING: Auto-confirm enabled - proceeding without prompts"
fi

if [ "$AUTO_CONFIRM" = false ]; then
    echo "⚠️  WARNING: This will delete all Game Agent resources!"
    read -p "Are you sure? (yes/no): " confirm
    if [ "$confirm" != "yes" ]; then
        echo "❌ Teardown cancelled"
        exit 0
    fi
fi

# Which stacks were really found, so the closing summary cannot report a partial
# teardown as a complete one (#854). UNKNOWN_STACKS holds the ones whose lookup
# itself failed: those are not known to be gone, so the run is incomplete.
DELETED_STACKS=()
MISSING_STACKS=()
UNKNOWN_STACKS=()
AGENTCORE_OUTCOME="none"
MEMORY_OUTCOME="none"
# AgentCore Memories and orphaned resources whose deletion failed for a reason
# other than ResourceNotFound, so they are not known to be gone.
UNKNOWN_AGENTCORE=()
# Orphan listings that failed: an unchecked listing is not proof that nothing
# was left behind, so it also makes the run incomplete.
UNCHECKED_ORPHANS=()
AGENTCORE_STATE_KEPT=false

# The two teardown helpers run as separate processes, so they record their own
# stack outcomes in this file for the closing summary to read.
TEARDOWN_OUTCOME_FILE=$(mktemp)
export TEARDOWN_OUTCOME_FILE
# The orphan listings' stderr, kept so a failed listing can name its cause.
AGENTCORE_LIST_ERR=$(mktemp)
trap 'rm -f "$TEARDOWN_OUTCOME_FILE" "$AGENTCORE_LIST_ERR"' EXIT

# Looks up one CloudFormation stack and sets STACK_STATE to present, absent or
# unknown. A stack counts as absent only on CloudFormation's explicit
# stack-does-not-exist ValidationError: any other failure (AccessDenied,
# throttling, a network error) is not proof the stack is gone, so it is reported,
# left in place, and makes the run incomplete.
lookup_stack() {
    local stack_name="$1" output
    if output=$(aws cloudformation describe-stacks \
            --stack-name "$stack_name" --region "$AWS_REGION" 2>&1); then
        STACK_STATE="present"
        return 0
    fi
    if [[ "$output" == *ValidationError* && "$output" == *"does not exist"* ]]; then
        STACK_STATE="absent"
        return 0
    fi
    STACK_STATE="unknown"
    UNKNOWN_STACKS+=("$stack_name")
    echo "❌ Could not determine whether $stack_name exists - it was left in place"
    [ -n "$output" ] && echo "   ${output%%$'\n'*}"
    return 0
}

# Looks up one AgentCore runtime and sets RUNTIME_LOOKUP_STATE to present, gone or
# unknown. Only an explicit ResourceNotFound answer confirms the runtime is gone;
# any other failure leaves it unknown, with the CLI's message in
# RUNTIME_LOOKUP_ERROR.
lookup_agentcore_runtime() {
    local runtime_id="$1" output
    RUNTIME_LOOKUP_ERROR=""
    if output=$(aws bedrock-agentcore-control get-agent-runtime \
            --agent-runtime-id "$runtime_id" --region "$AWS_REGION" 2>&1); then
        RUNTIME_LOOKUP_STATE="present"
        return 0
    fi
    if [[ "$output" == *ResourceNotFound* ]]; then
        RUNTIME_LOOKUP_STATE="gone"
        return 0
    fi
    RUNTIME_LOOKUP_STATE="unknown"
    RUNTIME_LOOKUP_ERROR="${output%%$'\n'*}"
    return 0
}

# Runs one bedrock-agentcore-control deletion and sets AGENTCORE_DELETE_STATE to
# deleted, gone or unknown. As with the lookups, only an explicit
# ResourceNotFound answer means the resource is already gone: an AccessDenied,
# throttled or conflicting deletion used to be reported as "already deleted"
# while the resource kept running (#868). An unknown deletion is added to
# UNKNOWN_AGENTCORE and makes the run incomplete.
# Usage: delete_agentcore_resource <label> <operation> <arguments...>
delete_agentcore_resource() {
    local label="$1" output
    shift
    if output=$(aws bedrock-agentcore-control "$@" --region "$AWS_REGION" 2>&1); then
        AGENTCORE_DELETE_STATE="deleted"
        echo "✅ $label deleted"
        return 0
    fi
    if [[ "$output" == *ResourceNotFound* ]]; then
        AGENTCORE_DELETE_STATE="gone"
        echo "ℹ️  $label was already deleted"
        return 0
    fi
    AGENTCORE_DELETE_STATE="unknown"
    UNKNOWN_AGENTCORE+=("$label")
    echo "❌ Could not delete $label - it may still exist"
    [ -n "$output" ] && echo "   ${output%%$'\n'*}"
    return 0
}

# Prints the first line of a captured CLI error, indented under the message it
# explains, the way the lookups report theirs.
print_first_line() {
    local first_line=""
    if [ -s "$1" ]; then
        # read answers non-zero on a last line without a newline; set -e must
        # not end the teardown over it.
        IFS= read -r first_line < "$1" || true
    fi
    if [ -n "$first_line" ]; then
        echo "   $first_line"
    fi
    return 0
}

# Folds the stack outcomes the helpers recorded into this script's own lists.
read_helper_outcomes() {
    local outcome stack_name
    [ -s "$TEARDOWN_OUTCOME_FILE" ] || return 0
    while read -r outcome stack_name; do
        [ -n "$stack_name" ] || continue
        case "$outcome" in
            deleted) DELETED_STACKS+=("$stack_name") ;;
            missing) MISSING_STACKS+=("$stack_name") ;;
            *)       UNKNOWN_STACKS+=("$stack_name") ;;
        esac
    done < "$TEARDOWN_OUTCOME_FILE"
    : > "$TEARDOWN_OUTCOME_FILE"
    return 0
}

# Step 0: Delete security infrastructure first (WAF is attached to frontend ALB)
echo ""
echo "🗑️  Step 0: Deleting security infrastructure (WAF + CloudTrail)..."
lookup_stack "${PROJECT_NAME}-security"
if [ "$STACK_STATE" = "present" ]; then
  # Stop CloudTrail logging before deletion
  aws cloudtrail stop-logging --name ${PROJECT_NAME}-trail --region $AWS_REGION 2>/dev/null || true

  # Empty the CloudTrail logs bucket (versioned bucket requires deleting all versions)
  CLOUDTRAIL_BUCKET="${PROJECT_NAME}-cloudtrail-logs-${AWS_ACCOUNT_ID}-${AWS_REGION}"
  if aws s3api head-bucket --bucket "$CLOUDTRAIL_BUCKET" 2>/dev/null; then
    echo "   Emptying CloudTrail logs bucket (versioned)..."
    # Use batch delete for efficiency and reliability
    while true; do
      # Get versions and delete markers
      VERSIONS=$(aws s3api list-object-versions --bucket "$CLOUDTRAIL_BUCKET" --max-keys 1000 --output json 2>/dev/null)

      # Build delete request JSON for batch deletion (versions + delete markers)
      DELETE_JSON=$(echo "$VERSIONS" | jq -c '{Objects: [(.Versions // [])[], (.DeleteMarkers // [])[]] | map({Key: .Key, VersionId: .VersionId})}' 2>/dev/null)

      # Check if there are objects to delete
      OBJECT_COUNT=$(echo "$DELETE_JSON" | jq '.Objects | length' 2>/dev/null)
      if [ -z "$OBJECT_COUNT" ] || [ "$OBJECT_COUNT" = "0" ]; then
        echo "   ✅ Bucket emptied"
        break
      fi

      # Batch delete using temp file (more reliable than stdin)
      echo "   Deleting $OBJECT_COUNT object versions..."
      DELETE_FILE=$(mktemp)
      echo "$DELETE_JSON" > "$DELETE_FILE"
      aws s3api delete-objects --bucket "$CLOUDTRAIL_BUCKET" --delete "file://${DELETE_FILE}" --region $AWS_REGION >/dev/null 2>&1
      rm -f "$DELETE_FILE"

      # Check if there are more objects (pagination)
      HAS_MORE=$(echo "$VERSIONS" | jq -r '.IsTruncated // false')
      if [ "$HAS_MORE" != "true" ]; then
        # Verify bucket is actually empty before declaring success
        REMAINING=$(aws s3api list-object-versions --bucket "$CLOUDTRAIL_BUCKET" --max-keys 1 --output json 2>/dev/null | jq '[(.Versions // []), (.DeleteMarkers // [])] | add | length')
        if [ "$REMAINING" = "0" ] || [ -z "$REMAINING" ]; then
          echo "   ✅ Bucket emptied"
          break
        fi
        # If objects remain, continue loop
      fi
    done
  fi

  aws cloudformation delete-stack --stack-name ${PROJECT_NAME}-security --region $AWS_REGION
  echo "⏳ Waiting for security stack deletion..."
  aws cloudformation wait stack-delete-complete --stack-name ${PROJECT_NAME}-security --region $AWS_REGION
  echo "✅ Security infrastructure deleted"
  DELETED_STACKS+=("${PROJECT_NAME}-security")
elif [ "$STACK_STATE" = "absent" ]; then
  echo "⚠️  Security stack not found"
  MISSING_STACKS+=("${PROJECT_NAME}-security")
fi

# Step 1: Delete observability CloudFormation stack
echo ""
echo "🗑️  Step 1: Deleting observability stack..."
lookup_stack "${PROJECT_NAME}-observability"
if [ "$STACK_STATE" = "present" ]; then
  aws cloudformation delete-stack --stack-name ${PROJECT_NAME}-observability --region $AWS_REGION
  echo "⏳ Waiting for observability stack deletion..."
  aws cloudformation wait stack-delete-complete --stack-name ${PROJECT_NAME}-observability --region $AWS_REGION
  echo "✅ Observability stack deleted"
  DELETED_STACKS+=("${PROJECT_NAME}-observability")
elif [ "$STACK_STATE" = "absent" ]; then
  echo "⚠️  Observability stack not found"
  MISSING_STACKS+=("${PROJECT_NAME}-observability")
fi

# Step 1.5: Delete Knowledge Bases
echo ""
echo "🗑️  Step 1.5: Deleting Knowledge Bases..."
# The helper exits non-zero when a stack could not be confirmed deleted. Its
# outcomes reach the summary through TEARDOWN_OUTCOME_FILE, so keep going with
# the rest of the teardown rather than letting set -e stop it here, and count a
# failed helper as an incomplete run in case it recorded nothing.
KB_HELPER_STATUS=0
AWS_REGION="$AWS_REGION" bash scripts/infrastructure/teardown-kb.sh --yes || KB_HELPER_STATUS=$?

# Step 1.6: Delete Bedrock Managed Prompts
echo ""
echo "🗑️  Step 1.6: Deleting Bedrock Managed Prompts..."
AWS_REGION="$AWS_REGION" bash scripts/infrastructure/teardown-prompts.sh

# Both helpers have run: fold the stack outcomes they recorded into the lists the
# closing summary reports, so a Knowledge Base stack this script never looks up
# itself cannot be left out of it. teardown-prompts.sh deletes managed prompts
# rather than stacks, so it has no stack outcome to record.
read_helper_outcomes

# Step 2: Delete frontend CloudFormation stack
echo ""
echo "🗑️  Step 2: Deleting frontend..."
lookup_stack "${PROJECT_NAME}-frontend"
if [ "$STACK_STATE" = "present" ]; then
  aws cloudformation delete-stack --stack-name ${PROJECT_NAME}-frontend --region $AWS_REGION
  echo "⏳ Waiting for frontend stack deletion..."
  aws cloudformation wait stack-delete-complete --stack-name ${PROJECT_NAME}-frontend --region $AWS_REGION
  echo "✅ Frontend deleted"
  DELETED_STACKS+=("${PROJECT_NAME}-frontend")
elif [ "$STACK_STATE" = "absent" ]; then
  echo "⚠️  Frontend stack not found"
  MISSING_STACKS+=("${PROJECT_NAME}-frontend")
fi

# Step 2b: Delete the frontend VPC (created only in accounts without a default VPC)
# A failed lookup is reported and left in place, as for every other stack, and
# an absent stack is listed as not found, as Remove-GameAgent does.
lookup_stack "${PROJECT_NAME}-frontend-network"
if [ "$STACK_STATE" = "present" ]; then
  echo "🗑️  Deleting frontend network..."
  aws cloudformation delete-stack --stack-name ${PROJECT_NAME}-frontend-network --region $AWS_REGION
  aws cloudformation wait stack-delete-complete --stack-name ${PROJECT_NAME}-frontend-network --region $AWS_REGION
  echo "✅ Frontend network deleted"
  DELETED_STACKS+=("${PROJECT_NAME}-frontend-network")
elif [ "$STACK_STATE" = "absent" ]; then
  MISSING_STACKS+=("${PROJECT_NAME}-frontend-network")
fi

# Step 3: Clean up legacy EKS MCP infrastructure (if any)
echo ""
echo "🗑️  Step 3: Cleaning up legacy EKS MCP infrastructure..."

# Step 3.5: Delete Bedrock Guardrails
echo ""
echo "🗑️  Step 3.5: Deleting Bedrock Guardrails..."
lookup_stack "${PROJECT_NAME}-guardrails"
if [ "$STACK_STATE" = "present" ]; then
  aws cloudformation delete-stack --stack-name ${PROJECT_NAME}-guardrails --region $AWS_REGION
  echo "⏳ Waiting for guardrails stack deletion..."
  aws cloudformation wait stack-delete-complete --stack-name ${PROJECT_NAME}-guardrails --region $AWS_REGION
  echo "✅ Guardrails deleted"
  DELETED_STACKS+=("${PROJECT_NAME}-guardrails")
elif [ "$STACK_STATE" = "absent" ]; then
  echo "⚠️  Guardrails stack not found"
  MISSING_STACKS+=("${PROJECT_NAME}-guardrails")
fi

# Step 4: Delete AgentCore Runtime and Memory
echo ""
echo "🗑️  Step 4: Deleting AgentCore Runtime and Memory..."
cd backend
if [ -f .bedrock_agentcore.yaml ]; then
    # Extract runtime ID and memory ID before destroying
    RUNTIME_ARN=$(yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_arn' .bedrock_agentcore.yaml 2>/dev/null)
    RUNTIME_ID=$(echo "$RUNTIME_ARN" | awk -F'/' '{print $NF}')
    MEMORY_ID=$(yq eval '.agents.gameagentruntime.memory.memory_id' .bedrock_agentcore.yaml 2>/dev/null)

    # Delete Memory FIRST (before runtime)
    if [ -n "$MEMORY_ID" ] && [ "$MEMORY_ID" != "null" ]; then
        echo "🗑️  Deleting AgentCore Memory: $MEMORY_ID"
        delete_agentcore_resource "AgentCore Memory $MEMORY_ID" delete-memory --memory-id "$MEMORY_ID"
        MEMORY_OUTCOME="$AGENTCORE_DELETE_STATE"
    else
        echo "⚠️  No memory ID found in configuration"
    fi

    # Delete AgentCore Runtime (including ECR repository)
    echo "🗑️  Deleting AgentCore Runtime: $RUNTIME_ID"
    DESTROY_FAILED=false
    if ! uv run agentcore destroy --force --delete-ecr-repo; then
        DESTROY_FAILED=true
        echo "⚠️  agentcore destroy failed - verifying the runtime directly"
    fi

    # CRITICAL: Wait for runtime deletion to complete. The old loop read any
    # failed get-agent-runtime call as proof the runtime was gone, so an
    # AccessDenied answer reported a deletion that had not happened and the state
    # file was removed anyway, leaving nothing to retry with. Only an explicit
    # ResourceNotFound confirms it.
    if [ -n "$RUNTIME_ID" ] && [ "$RUNTIME_ID" != "null" ]; then
        echo "⏳ Waiting for AgentCore Runtime deletion to complete..."
        MAX_WAIT=300  # 5 minutes max
        ELAPSED=0
        lookup_agentcore_runtime "$RUNTIME_ID"
        while [ "$RUNTIME_LOOKUP_STATE" = "present" ] && [ $ELAPSED -lt $MAX_WAIT ]; do
            echo "   Still deleting... (${ELAPSED}s elapsed)"
            sleep 10
            ELAPSED=$((ELAPSED + 10))
            lookup_agentcore_runtime "$RUNTIME_ID"
        done

        case "$RUNTIME_LOOKUP_STATE" in
            gone)
                echo "✅ AgentCore Runtime deleted"
                ;;
            present)
                AGENTCORE_OUTCOME="unknown"
                echo "⚠️  Warning: Runtime deletion timeout after ${MAX_WAIT}s"
                echo "   The runtime still answers in $AWS_REGION, so it was not deleted"
                ;;
            *)
                if [ "$DESTROY_FAILED" = true ]; then
                    # Both the deletion and its verification failed, so nothing
                    # here says the runtime is gone.
                    AGENTCORE_OUTCOME="unknown"
                    echo "❌ Could not verify that AgentCore Runtime $RUNTIME_ID was deleted"
                    [ -n "$RUNTIME_LOOKUP_ERROR" ] && echo "   $RUNTIME_LOOKUP_ERROR"
                else
                    echo "✅ AgentCore Runtime deleted"
                fi
                ;;
        esac
    fi

    # The state file names the runtime and the Memory a retry needs, so keep it
    # whenever either deletion was not confirmed: removing it was what made the
    # reported teardown unrecoverable (#854, #868).
    if [ "$AGENTCORE_OUTCOME" = "unknown" ] || [ ${#UNKNOWN_AGENTCORE[@]} -gt 0 ]; then
        AGENTCORE_STATE_KEPT=true
        echo "ℹ️  Keeping .bedrock_agentcore.yaml so the teardown can be retried"
    else
        rm -f .bedrock_agentcore.yaml
    fi
else
    echo "⚠️  No runtime configuration found"
fi

# Fallback: Clean up any orphaned gameagent memories/runtimes by querying AWS directly
echo ""
echo "🔍 Checking for orphaned AgentCore resources..."

# Clean up orphaned runtimes. A runtime or Memory already DELETING is skipped:
# its deletion was already requested (Step 4's Memory usually is), and a second
# request can be refused with a ConflictException that is not a failure to report.
if ORPHAN_RUNTIMES=$(aws bedrock-agentcore-control list-agent-runtimes \
        --region "$AWS_REGION" \
        --query 'agentRuntimes[?starts_with(agentRuntimeName, `gameagent`) && status != `DELETING`].agentRuntimeId' \
        --output text 2>"$AGENTCORE_LIST_ERR"); then
    for ORPHAN_ID in $ORPHAN_RUNTIMES; do
        # Step 4 already reported this runtime's unconfirmed deletion.
        [ "$ORPHAN_ID" = "${RUNTIME_ID:-}" ] && [ "$AGENTCORE_OUTCOME" = "unknown" ] && continue
        echo "🗑️  Deleting orphaned runtime: $ORPHAN_ID"
        delete_agentcore_resource "orphaned AgentCore Runtime $ORPHAN_ID" \
            delete-agent-runtime --agent-runtime-id "$ORPHAN_ID"
    done
else
    UNCHECKED_ORPHANS+=("runtimes")
    echo "❌ Could not list AgentCore runtimes, so orphaned runtimes were not checked"
    print_first_line "$AGENTCORE_LIST_ERR"
fi

# Clean up orphaned memories
if ORPHAN_MEMORIES=$(aws bedrock-agentcore-control list-memories \
        --region "$AWS_REGION" \
        --query 'memories[?starts_with(id, `gameagent`) && status != `DELETING`].id' \
        --output text 2>"$AGENTCORE_LIST_ERR"); then
    if [ -n "$ORPHAN_MEMORIES" ]; then
        for ORPHAN_ID in $ORPHAN_MEMORIES; do
            # Step 4 already reported this Memory's failed deletion.
            [ "$ORPHAN_ID" = "${MEMORY_ID:-}" ] && [ "$MEMORY_OUTCOME" = "unknown" ] && continue
            echo "🗑️  Deleting orphaned memory: $ORPHAN_ID"
            delete_agentcore_resource "orphaned AgentCore Memory $ORPHAN_ID" \
                delete-memory --memory-id "$ORPHAN_ID"
        done
    else
        echo "✅ No orphaned memories found"
    fi
else
    UNCHECKED_ORPHANS+=("memories")
    echo "❌ Could not list AgentCore memories, so orphaned memories were not checked"
    print_first_line "$AGENTCORE_LIST_ERR"
fi

cd ..

# Step 5: Delete base infrastructure (ECR repos auto-deleted via EmptyOnDelete)
echo ""
echo "🗑️  Step 5: Deleting base infrastructure..."

# Step 5a: Delete access logs bucket (has DeletionPolicy: Retain in CloudFormation)
ACCESS_LOGS_BUCKET="${PROJECT_NAME}-access-logs-${AWS_ACCOUNT_ID}-${AWS_REGION}"
if aws s3api head-bucket --bucket "$ACCESS_LOGS_BUCKET" 2>/dev/null; then
    echo "🗑️  Deleting access logs bucket: $ACCESS_LOGS_BUCKET"
    aws s3 rb "s3://${ACCESS_LOGS_BUCKET}" --force --region $AWS_REGION 2>/dev/null && \
        echo "✅ Access logs bucket deleted" || \
        echo "⚠️  Could not delete access logs bucket (may be already empty/deleted)"
else
    echo "ℹ️  Access logs bucket not found"
fi

# Step 5a2: Empty the frontend CodeBuild source bucket so CloudFormation can delete it
FRONTEND_BUILD_BUCKET="${PROJECT_NAME}-frontend-build-${AWS_ACCOUNT_ID}-${AWS_REGION}"
if aws s3api head-bucket --bucket "$FRONTEND_BUILD_BUCKET" 2>/dev/null; then
    echo "🗑️  Emptying frontend build source bucket: $FRONTEND_BUILD_BUCKET"
    aws s3 rm "s3://${FRONTEND_BUILD_BUCKET}" --recursive --region $AWS_REGION >/dev/null 2>&1 || \
        echo "⚠️  Could not empty the frontend build source bucket"
fi

# Step 5b: Delete CloudFormation stack
lookup_stack "${PROJECT_NAME}-infrastructure"
if [ "$STACK_STATE" = "present" ]; then
  aws cloudformation delete-stack --stack-name ${PROJECT_NAME}-infrastructure --region $AWS_REGION
  echo "⏳ Waiting for base infrastructure deletion..."
  aws cloudformation wait stack-delete-complete --stack-name ${PROJECT_NAME}-infrastructure --region $AWS_REGION
  echo "✅ Base infrastructure deleted"
  DELETED_STACKS+=("${PROJECT_NAME}-infrastructure")
elif [ "$STACK_STATE" = "absent" ]; then
  echo "⚠️  Infrastructure stack not found"
  MISSING_STACKS+=("${PROJECT_NAME}-infrastructure")
fi

# Step 5c: Delete Solution ID tracking stack
echo ""
echo "🗑️  Step 5c: Deleting Solution ID tracking stack..."
lookup_stack "${PROJECT_NAME}-solution-tracking"
if [ "$STACK_STATE" = "present" ]; then
  aws cloudformation delete-stack --stack-name ${PROJECT_NAME}-solution-tracking --region $AWS_REGION
  aws cloudformation wait stack-delete-complete --stack-name ${PROJECT_NAME}-solution-tracking --region $AWS_REGION
  echo "✅ Solution tracking stack deleted"
  DELETED_STACKS+=("${PROJECT_NAME}-solution-tracking")
elif [ "$STACK_STATE" = "absent" ]; then
  echo "ℹ️  Solution tracking stack not found (already deleted or never deployed)"
  MISSING_STACKS+=("${PROJECT_NAME}-solution-tracking")
fi

# Step 6: Clean up downloaded KB documentation
echo ""
echo "🗑️  Step 6: Cleaning up downloaded documentation..."
if [ -d "docs/kb-sources" ]; then
    rm -rf docs/kb-sources/*/*.md
    echo "✅ Removed downloaded markdown files"
fi
if [ -d "docs/.kb-cache" ]; then
    rm -rf docs/.kb-cache
    echo "✅ Removed scraper cache"
fi

echo ""
echo "========================================="
TEARDOWN_INCOMPLETE=false
if [ ${#UNKNOWN_STACKS[@]} -gt 0 ] || [ "$AGENTCORE_OUTCOME" = "unknown" ] \
        || [ ${#UNKNOWN_AGENTCORE[@]} -gt 0 ] || [ ${#UNCHECKED_ORPHANS[@]} -gt 0 ] \
        || [ "$KB_HELPER_STATUS" -ne 0 ]; then
    # A resource whose state could not be established is still billing, so this
    # run is incomplete however much else succeeded.
    TEARDOWN_INCOMPLETE=true
    echo "⚠️  Game Agent teardown is incomplete!"
    if [ ${#DELETED_STACKS[@]} -gt 0 ]; then
        echo "   Stacks deleted: ${DELETED_STACKS[*]}"
    fi
    if [ ${#UNKNOWN_STACKS[@]} -gt 0 ]; then
        echo "   Stacks that could not be checked: ${UNKNOWN_STACKS[*]}"
        echo "   Those lookups failed, so the stacks are not known to be gone."
    fi
    if [ "$AGENTCORE_OUTCOME" = "unknown" ]; then
        echo "   AgentCore Runtime: the deletion could not be confirmed."
    fi
    if [ ${#UNKNOWN_AGENTCORE[@]} -gt 0 ]; then
        echo "   AgentCore resources that could not be deleted:"
        for resource in "${UNKNOWN_AGENTCORE[@]}"; do
            echo "     - $resource"
        done
    fi
    if [ "$KB_HELPER_STATUS" -ne 0 ]; then
        echo "   Knowledge Base helper: exited with status $KB_HELPER_STATUS (see its output above)."
    fi
    if [ ${#UNCHECKED_ORPHANS[@]} -gt 0 ]; then
        for kind in "${UNCHECKED_ORPHANS[@]}"; do
            echo "   Orphaned AgentCore $kind could not be listed, so they were not checked."
        done
    fi
    if [ "$AGENTCORE_STATE_KEPT" = true ]; then
        echo "   $AGENTCORE_STATE_FILE was kept so the teardown can be retried."
    fi
    if [ ${#MISSING_STACKS[@]} -gt 0 ]; then
        echo "   Stacks not found: ${MISSING_STACKS[*]}"
    fi
    echo ""
    echo "   Fix the cause, re-run the teardown, then check the account."
elif [ ${#DELETED_STACKS[@]} -gt 0 ]; then
    echo "🎉 Game Agent teardown completed successfully!"
    echo "   Stacks deleted: ${DELETED_STACKS[*]}"
    if [ ${#MISSING_STACKS[@]} -gt 0 ]; then
        echo "   Stacks not found: ${MISSING_STACKS[*]}"
    fi
elif [ "$DEPLOYMENT_STATE_FOUND" = true ]; then
    # A deployment state existed, so Step 4 tore down the AgentCore resources it
    # recorded, yet not one stack matched. That is a partial teardown and must
    # not read as a complete one (#854).
    TEARDOWN_INCOMPLETE=true
    echo "⚠️  Game Agent teardown is incomplete!"
    echo "   No Game Agent stack was found in $AWS_REGION."
    echo "   Stacks not found: ${MISSING_STACKS[*]}"
    echo "   A deployment state file was present, so the AgentCore resources it"
    echo "   recorded were torn down."
    echo ""
    echo "   If the stacks were deployed to another Region, tear that Region down too:"
    echo "     AWS_REGION=<deployment region> bash scripts/teardown.sh"
else
    echo "ℹ️  Nothing to tear down: no Game Agent stack was found in $AWS_REGION"
    echo "   and there was no deployment state file."
fi
echo ""

# IMPORTANT: Preserve account-wide observability resources
echo ""
echo "========================================="
echo "ℹ️  ACCOUNT-WIDE RESOURCES PRESERVED"
echo "========================================="
echo ""
echo "The following account-wide observability resources were NOT deleted:"
echo "  - /aws/spans (CloudWatch Transaction Search log group)"
echo "  - /aws/spans/default (CloudWatch Transaction Search log group)"
echo "  - CloudWatch Transaction Search configuration"
echo "  - X-Ray resource policies"
echo ""
echo "These are shared resources that may be used by other applications."
echo "They will continue to function for other deployments in this account."
echo ""
if [ "$TEARDOWN_INCOMPLETE" = true ]; then
    echo "⚠️  Teardown incomplete - review the summary above"
    exit 1
fi
echo "✅ Teardown complete (application-specific resources deleted)"
