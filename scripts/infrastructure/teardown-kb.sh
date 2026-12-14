#!/bin/bash

# Game Agent - Knowledge Base Teardown
# Tears down all 3 knowledge bases

REGION="${AWS_REGION:-us-west-2}"
PROJECT_NAME="game-agent"

echo "=================================================="
echo " 🧠 Tearing down Knowledge Base Stacks"
echo "=================================================="
echo "Region: $REGION"
echo ""

# The parent teardown (scripts/teardown.sh) reports what every step found, so
# record each stack outcome where it can read it: "deleted", "missing" or
# "unknown". An unset TEARDOWN_OUTCOME_FILE means a standalone run - nothing is
# written and nothing else changes.
record_stack_outcome() {
  if [ -n "${TEARDOWN_OUTCOME_FILE:-}" ]; then
    printf '%s %s\n' "$1" "$2" >> "$TEARDOWN_OUTCOME_FILE"
  fi
  return 0
}

# Looks up one CloudFormation stack and sets KB_STACK_STATE to present, absent or
# unknown, with the CLI's first line in KB_STACK_LOOKUP_ERROR. A stack counts as
# absent only on CloudFormation's explicit stack-does-not-exist ValidationError:
# any other failure (AccessDenied, throttling, a network error) is not proof it is
# gone. Both the check before the deletion and the re-check after a failed wait go
# through here, so neither can read a failed lookup as an absent stack (#869).
lookup_kb_stack() {
  local stack_name="$1" output
  KB_STACK_LOOKUP_ERROR=""
  if output=$(aws cloudformation describe-stacks --stack-name "$stack_name" --region "$REGION" 2>&1); then
    KB_STACK_STATE="present"
    return 0
  fi
  if [[ "$output" == *ValidationError* && "$output" == *"does not exist"* ]]; then
    KB_STACK_STATE="absent"
    return 0
  fi
  KB_STACK_STATE="unknown"
  KB_STACK_LOOKUP_ERROR="${output%%$'\n'*}"
  return 0
}

# Function to delete KB stack
delete_kb_stack() {
  local KB_NAME=$1
  local STACK_NAME="${PROJECT_NAME}-kb-${KB_NAME}"

  # Check if stack exists before deleting anything.
  lookup_kb_stack "$STACK_NAME"
  if [ "$KB_STACK_STATE" = "absent" ]; then
    echo "⚠️  Stack $STACK_NAME does not exist, skipping"
    record_stack_outcome missing "$STACK_NAME"
    return 0
  fi
  if [ "$KB_STACK_STATE" = "unknown" ]; then
    echo "❌ Could not determine whether $STACK_NAME exists - it was left in place"
    [ -n "$KB_STACK_LOOKUP_ERROR" ] && echo "   $KB_STACK_LOOKUP_ERROR"
    record_stack_outcome unknown "$STACK_NAME"
    return 0
  fi

  # Empty document bucket before deleting stack (required for non-empty buckets)
  echo "🗑️  Emptying $KB_NAME document bucket..."
  BUCKET_NAME=$(aws cloudformation describe-stacks \
    --stack-name "$STACK_NAME" \
    --region "$REGION" \
    --query 'Stacks[0].Outputs[?OutputKey==`DocumentBucketName`].OutputValue' \
    --output text 2>/dev/null || echo "")

  if [ -n "$BUCKET_NAME" ]; then
    # Check if bucket exists before trying to empty it
    if aws s3api head-bucket --bucket "$BUCKET_NAME" --region "$REGION" 2>/dev/null; then
      aws s3 rm "s3://$BUCKET_NAME" --recursive --region "$REGION" 2>/dev/null || true
      echo "✅ Bucket emptied"
    else
      echo "⚠️  Bucket $BUCKET_NAME doesn't exist (already deleted)"
    fi
  fi

  echo "🗑️  Deleting $KB_NAME KB stack..."
  aws cloudformation delete-stack \
    --stack-name "$STACK_NAME" \
    --region "$REGION"

  echo "⏳ Waiting for $KB_NAME KB deletion (this may take a minute)..."
  if aws cloudformation wait stack-delete-complete \
    --stack-name "$STACK_NAME" \
    --region "$REGION" 2>&1; then
    echo "✅ $KB_NAME KB torn down"
    record_stack_outcome deleted "$STACK_NAME"
  else
    # The wait failed, so re-check. The old check discarded CloudFormation's
    # answer and read any failed lookup as proof the stack was gone, so a
    # throttled or denied re-check recorded a stack that still exists as deleted
    # and the parent teardown reported success (#869). Only the explicit
    # stack-does-not-exist answer confirms the deletion finished.
    lookup_kb_stack "$STACK_NAME"
    case "$KB_STACK_STATE" in
      absent)
        echo "✅ $KB_NAME KB torn down (verified)"
        record_stack_outcome deleted "$STACK_NAME"
        ;;
      present)
        echo "❌ $KB_NAME KB stack deletion failed - stack still exists!"
        record_stack_outcome unknown "$STACK_NAME"
        return 1
        ;;
      *)
        echo "❌ Could not verify that $STACK_NAME was deleted - it is not known to be gone"
        [ -n "$KB_STACK_LOOKUP_ERROR" ] && echo "   $KB_STACK_LOOKUP_ERROR"
        record_stack_outcome unknown "$STACK_NAME"
        return 1
        ;;
    esac
  fi
  return 0
}

# Delete all KB stacks
delete_kb_stack "gamelift"
delete_kb_stack "eks"
delete_kb_stack "cost"

# Clean up .env.local
ENV_FILE="$(cd "$(dirname "$0")/../../backend" && pwd)/.env.local"
if [ -f "$ENV_FILE" ]; then
  sed -i.bak '/^GAMELIFT_KB_ID=/d' "$ENV_FILE" 2>/dev/null || true
  sed -i.bak '/^EKS_KB_ID=/d' "$ENV_FILE" 2>/dev/null || true
  sed -i.bak '/^COST_KB_ID=/d' "$ENV_FILE" 2>/dev/null || true
  sed -i.bak '/^KNOWLEDGE_BASE_ID=/d' "$ENV_FILE" 2>/dev/null || true
  rm -f "$ENV_FILE.bak"
  echo "✅ Cleaned up $ENV_FILE"
fi

echo ""
echo "✅ All Knowledge Bases torn down!"
