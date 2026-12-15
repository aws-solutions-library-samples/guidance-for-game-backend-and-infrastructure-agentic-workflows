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
# Stacks this run could not confirm deleted, so a standalone run ends on an
# incomplete summary and a non-zero exit instead of "All Knowledge Bases torn
# down!".
KB_UNCONFIRMED=()
# Short KB names ("gamelift", "eks", "cost") this run saw gone: deleted, or
# already missing. Only their IDs leave backend/.env.local, so a stack with an
# unknown outcome keeps the ID a retry or a local check still needs (#872, #874).
KB_CONFIRMED_GONE=()

record_stack_outcome() {
  local OUTCOME="$1" STACK="$2"
  if [ "$OUTCOME" = "unknown" ]; then
    KB_UNCONFIRMED+=("$STACK")
  else
    KB_CONFIRMED_GONE+=("${STACK#"${PROJECT_NAME}-kb-"}")
  fi
  if [ -n "${TEARDOWN_OUTCOME_FILE:-}" ]; then
    printf '%s %s\n' "$OUTCOME" "$STACK" >> "$TEARDOWN_OUTCOME_FILE"
  fi
  return 0
}

# Function to delete KB stack
delete_kb_stack() {
  local KB_NAME=$1
  local STACK_NAME="${PROJECT_NAME}-kb-${KB_NAME}"
  local LOOKUP

  # Check if stack exists. It counts as missing only on CloudFormation's explicit
  # stack-does-not-exist ValidationError: any other failure (AccessDenied,
  # throttling, a network error) is not proof it is gone.
  if ! LOOKUP=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$REGION" 2>&1); then
    if [[ "$LOOKUP" == *ValidationError* && "$LOOKUP" == *"does not exist"* ]]; then
      echo "⚠️  Stack $STACK_NAME does not exist, skipping"
      record_stack_outcome missing "$STACK_NAME"
    else
      echo "❌ Could not determine whether $STACK_NAME exists - it was left in place"
      [ -n "$LOOKUP" ] && echo "   ${LOOKUP%%$'\n'*}"
      record_stack_outcome unknown "$STACK_NAME"
    fi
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
    # Verify it's actually gone. As with the first lookup, only CloudFormation's
    # explicit stack-does-not-exist answer proves that: a throttled or denied
    # re-check used to be read as a completed deletion (#869).
    if LOOKUP=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$REGION" 2>&1); then
      echo "❌ $KB_NAME KB stack deletion failed - stack still exists!"
      record_stack_outcome unknown "$STACK_NAME"
      return 1
    elif [[ "$LOOKUP" == *ValidationError* && "$LOOKUP" == *"does not exist"* ]]; then
      echo "✅ $KB_NAME KB torn down (verified)"
      record_stack_outcome deleted "$STACK_NAME"
    else
      echo "❌ Could not verify that $STACK_NAME was deleted - it was not recorded as deleted"
      [ -n "$LOOKUP" ] && echo "   ${LOOKUP%%$'\n'*}"
      record_stack_outcome unknown "$STACK_NAME"
      return 1
    fi
  fi
}

# Delete all KB stacks
delete_kb_stack "gamelift"
delete_kb_stack "eks"
delete_kb_stack "cost"

# Clean up .env.local. deploy-kb.sh writes the GBAW_-prefixed names and removes
# both spellings before writing, so both go here too: the backend reads the
# prefixed ones, and leaving them behind pointed it at deleted Knowledge Bases
# (#876). Only the stacks this run saw gone are cleared.
ENV_FILE="$(cd "$(dirname "$0")/../../backend" && pwd)/.env.local"
if [ -f "$ENV_FILE" ] && [ ${#KB_CONFIRMED_GONE[@]} -gt 0 ]; then
  KB_ID_NAMES=()
  for KB_NAME in "${KB_CONFIRMED_GONE[@]}"; do
    # tr, not ${KB_NAME^^}: macOS still ships bash 3.2.
    KB_ID_STEM=$(printf '%s' "$KB_NAME" | tr '[:lower:]' '[:upper:]')
    KB_ID_NAMES+=("${KB_ID_STEM}_KB_ID" "GBAW_${KB_ID_STEM}_KB_ID")
  done
  # The legacy single-KB names belong to no one stack, so they go only once
  # every stack is confirmed gone.
  if [ ${#KB_UNCONFIRMED[@]} -eq 0 ]; then
    KB_ID_NAMES+=("KNOWLEDGE_BASE_ID" "GBAW_KNOWLEDGE_BASE_ID")
  fi

  KB_ENV_CLEANED=0
  for KB_ID_NAME in "${KB_ID_NAMES[@]}"; do
    grep -q "^${KB_ID_NAME}=" "$ENV_FILE" 2>/dev/null || continue
    sed -i.bak "/^${KB_ID_NAME}=/d" "$ENV_FILE" 2>/dev/null || true
    grep -q "^${KB_ID_NAME}=" "$ENV_FILE" 2>/dev/null || KB_ENV_CLEANED=1
  done
  rm -f "$ENV_FILE.bak"

  # Say it only when a line really went: the message used to report a cleanup
  # that had not happened.
  if [ "$KB_ENV_CLEANED" -eq 1 ]; then
    echo "✅ Cleaned up $ENV_FILE"
  fi
fi

echo ""
if [ ${#KB_UNCONFIRMED[@]} -gt 0 ]; then
  echo "⚠️  Knowledge Base teardown is incomplete!"
  echo "   Stacks not confirmed deleted: ${KB_UNCONFIRMED[*]}"
  echo "   Fix the cause and re-run the teardown."
  exit 1
fi
echo "✅ All Knowledge Bases torn down!"
