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
# Knowledge Bases whose stack was deleted or was already missing: only their IDs
# are removed from backend/.env.local, so an incomplete teardown keeps the IDs a
# retry or a local check still needs (#876).
KB_CONFIRMED=()

# Usage: record_stack_outcome <deleted|missing|unknown> <stack name> <KB name>
record_stack_outcome() {
  if [ "$1" = "unknown" ]; then
    KB_UNCONFIRMED+=("$2")
  else
    KB_CONFIRMED+=("$3")
  fi
  if [ -n "${TEARDOWN_OUTCOME_FILE:-}" ]; then
    printf '%s %s\n' "$1" "$2" >> "$TEARDOWN_OUTCOME_FILE"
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
      record_stack_outcome missing "$STACK_NAME" "$KB_NAME"
    else
      echo "❌ Could not determine whether $STACK_NAME exists - it was left in place"
      [ -n "$LOOKUP" ] && echo "   ${LOOKUP%%$'\n'*}"
      record_stack_outcome unknown "$STACK_NAME" "$KB_NAME"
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
    record_stack_outcome deleted "$STACK_NAME" "$KB_NAME"
  else
    # Verify it's actually gone. As with the first lookup, only CloudFormation's
    # explicit stack-does-not-exist answer proves that: a throttled or denied
    # re-check used to be read as a completed deletion (#869).
    if LOOKUP=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$REGION" 2>&1); then
      echo "❌ $KB_NAME KB stack deletion failed - stack still exists!"
      record_stack_outcome unknown "$STACK_NAME" "$KB_NAME"
      return 1
    elif [[ "$LOOKUP" == *ValidationError* && "$LOOKUP" == *"does not exist"* ]]; then
      echo "✅ $KB_NAME KB torn down (verified)"
      record_stack_outcome deleted "$STACK_NAME" "$KB_NAME"
    else
      echo "❌ Could not verify that $STACK_NAME was deleted - it was not recorded as deleted"
      [ -n "$LOOKUP" ] && echo "   ${LOOKUP%%$'\n'*}"
      record_stack_outcome unknown "$STACK_NAME" "$KB_NAME"
      return 1
    fi
  fi
}

# Delete all KB stacks
delete_kb_stack "gamelift"
delete_kb_stack "eks"
delete_kb_stack "cost"

# Clean up .env.local. The deployment writes the GBAW_-prefixed IDs; the
# unprefixed names are from older deployments. Remove both forms, but only for
# the Knowledge Bases confirmed gone (#876).
ENV_FILE="$(cd "$(dirname "$0")/../../backend" && pwd)/.env.local"
if [ -f "$ENV_FILE" ]; then
  ENV_PATTERNS=()
  for KB_NAME in "${KB_CONFIRMED[@]}"; do
    KB_VAR=$(printf '%s' "$KB_NAME" | tr '[:lower:]' '[:upper:]')
    ENV_PATTERNS+=("^(GBAW_)?${KB_VAR}_KB_ID=")
  done
  # The older single-Knowledge-Base ID goes only once every stack is gone.
  if [ ${#KB_UNCONFIRMED[@]} -eq 0 ]; then
    ENV_PATTERNS+=("^(GBAW_)?KNOWLEDGE_BASE_ID=")
  fi
  if [ ${#ENV_PATTERNS[@]} -gt 0 ]; then
    ENV_REGEX=$(IFS='|'; printf '%s' "${ENV_PATTERNS[*]}")
    if grep -Eq "$ENV_REGEX" "$ENV_FILE"; then
      if sed -E -i.bak "/$ENV_REGEX/d" "$ENV_FILE"; then
        rm -f "$ENV_FILE.bak"
        echo "✅ Removed Knowledge Base IDs from $ENV_FILE"
      else
        # Leave any backup sed made: it may be the only complete copy.
        echo "⚠️  Could not remove the Knowledge Base IDs from $ENV_FILE"
        echo "   Remove the GBAW_*_KB_ID lines of the deleted Knowledge Bases by hand."
      fi
    fi
  fi
  if [ ${#KB_UNCONFIRMED[@]} -gt 0 ]; then
    echo "ℹ️  Kept the Knowledge Base IDs of the stacks not confirmed deleted"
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
