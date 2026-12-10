#!/bin/bash
set -euo pipefail

# Create the AWS managed DynamoDB KMS key, and wait for it, before a stack needs it.
#
# Usage:
#   AWS_PROFILE=<profile> AWS_REGION=us-west-2 \
#     scripts/infrastructure/ensure-dynamodb-kms-key.sh
#
# Called by deploy.sh Step 1, before the base stack.
#
# CostReportSnapshotTable sets SSESpecification.SSEEnabled, which selects the AWS
# managed key alias/aws/dynamodb. KMS creates that key lazily on first use, and
# DynamoDB's KMS validation can run before the new key is visible: in a Region
# where the account had never used DynamoDB, the base stack failed with "KMS
# validation error: ... NotFoundException: Key '<arn>' does not exist" 217 ms
# after that same table creation had created the key, and the stack rolled back
# (issue #842). SSEEnabled stays as it is; it is the reviewed encryption posture
# for the snapshot table.
#
# DescribeKey on a predefined AWS alias creates the AWS managed key and
# associates the alias with it, so the first call below does the creation up
# front, before CloudFormation starts. KMS is eventually consistent, so the key
# is then polled by its own key ID (bounded) until it reports Enabled.
#
# This is a best-effort pre-warm: every AWS failure is a warning and the
# deployment continues. A deployer without kms:DescribeKey, or a Region where
# the key never reports Enabled in time, deploys exactly as it did before this
# step existed.

AWS_REGION="${AWS_REGION:-us-west-2}"

# The predefined AWS alias for the DynamoDB AWS managed key.
DYNAMODB_KEY_ALIAS="alias/aws/dynamodb"

# Bounded visibility poll. The interval is configurable so tests can exercise
# the never-visible path without sleeping. Ten checks three seconds apart is at
# most ~27s of waiting, and only when the key is not already available.
KMS_POLL_ATTEMPTS=10
KMS_POLL_SECONDS="${GBAW_DYNAMODB_KMS_POLL_SECONDS:-3}"

# Validate a whole-second setting as an integer in [0, max].
#   $1 setting name   $2 value   $3 maximum
validate_seconds() {
    local name="$1" value="$2" max="$3"
    if ! [[ "$value" =~ ^[0-9]{1,3}$ ]] || [ "$((10#$value))" -gt "$max" ]; then
        echo "❌ Error: ${name} must be an integer from 0 to ${max}"
        exit 1
    fi
}
validate_seconds GBAW_DYNAMODB_KMS_POLL_SECONDS "$KMS_POLL_SECONDS" 30
KMS_POLL_SECONDS=$((10#$KMS_POLL_SECONDS))

# Print the AWS error code from "An error occurred (<Code>) ...", or "unknown".
error_code_of() {
    if [[ "$1" =~ \(([A-Za-z0-9]+)\) ]]; then
        printf '%s\n' "${BASH_REMATCH[1]}"
    else
        printf 'unknown\n'
    fi
}

# Run describe-key for one key reference, reading one KeyMetadata field.
# Sets DESCRIBE_KEY_OUTPUT and returns the CLI exit status.
#   $1 key id, ARN or alias   $2 KeyMetadata field to query
describe_key() {
    local code=0
    DESCRIBE_KEY_OUTPUT="$(aws kms describe-key \
        --key-id "$1" \
        --region "$AWS_REGION" \
        --query "KeyMetadata.$2" \
        --output text 2>&1)" || code=$?
    return "$code"
}

echo "🔍 Checking the AWS managed DynamoDB key (${DYNAMODB_KEY_ALIAS})..."

# This call creates the AWS managed key when the Region does not have it yet.
if ! describe_key "$DYNAMODB_KEY_ALIAS" KeyId; then
    describe_error="$(error_code_of "$DESCRIBE_KEY_OUTPUT")"
    echo "⚠  Could not read ${DYNAMODB_KEY_ALIAS} (${describe_error}); continuing." >&2
    echo "   Allow kms:DescribeKey for this identity so the first deployment in a new Region" >&2
    echo "   creates the AWS managed DynamoDB key before the base stack, or run it once:" >&2
    echo "       aws kms describe-key --key-id ${DYNAMODB_KEY_ALIAS} --region ${AWS_REGION}" >&2
    exit 0
fi
KEY_ID="$DESCRIBE_KEY_OUTPUT"

# KeyMetadata.KeyId is a key UUID; accept the key ARN form too. The value is
# echoed back to the CLI, so anything else is refused rather than passed on.
if ! [[ "$KEY_ID" =~ ^(arn:[a-z0-9-]+:kms:[a-z0-9-]+:[0-9]{12}:key/)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
    echo "⚠  ${DYNAMODB_KEY_ALIAS} did not resolve to a key ID; continuing." >&2
    exit 0
fi

# KMS is eventually consistent: wait (bounded) until the key it just created is
# readable by its own ID and reports Enabled, so DynamoDB's KMS validation does
# not run against a key that is not visible yet.
ready=false
last_state="unknown"
for ((attempt = 1; attempt <= KMS_POLL_ATTEMPTS; attempt++)); do
    if describe_key "$KEY_ID" KeyState; then
        if [ "$DESCRIBE_KEY_OUTPUT" = "Enabled" ]; then
            ready=true
            break
        fi
        last_state="$DESCRIBE_KEY_OUTPUT"
    else
        last_state="$(error_code_of "$DESCRIBE_KEY_OUTPUT")"
    fi
    if [ "$attempt" -lt "$KMS_POLL_ATTEMPTS" ] && [ "$KMS_POLL_SECONDS" -gt 0 ]; then
        sleep "$KMS_POLL_SECONDS"
    fi
done

if [ "$ready" != true ]; then
    echo "⚠  The AWS managed DynamoDB key was not Enabled after ${KMS_POLL_ATTEMPTS} checks (${last_state}); continuing." >&2
    echo "   If the base stack rolls back on a KMS validation error, re-run the deployment." >&2
    exit 0
fi
echo "✅ AWS managed DynamoDB key ready"
