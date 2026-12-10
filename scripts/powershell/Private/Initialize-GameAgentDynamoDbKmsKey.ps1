function Initialize-GameAgentDynamoDbKmsKey {
    <#
    .SYNOPSIS
        Creates the AWS managed DynamoDB KMS key, and waits for it, before a stack needs it.
    .DESCRIPTION
        Mirrors scripts/infrastructure/ensure-dynamodb-kms-key.sh.

        CostReportSnapshotTable sets SSESpecification.SSEEnabled, which selects
        the AWS managed key alias/aws/dynamodb. KMS creates that key lazily on
        first use, and DynamoDB's KMS validation can run before the new key is
        visible: in a Region where the account had never used DynamoDB, the base
        stack failed with "KMS validation error: ... NotFoundException: Key
        '<arn>' does not exist" 217 ms after that same table creation had created
        the key, and the stack rolled back (issue #842).

        DescribeKey on a predefined AWS alias creates the AWS managed key and
        associates the alias with it, so the first call here does the creation up
        front, before CloudFormation starts. KMS is eventually consistent, so the
        key is then polled by its own key ID (bounded) until it reports Enabled.

        This is a best-effort pre-warm: every AWS failure is a warning and the
        function returns, so a deployer without kms:DescribeKey deploys exactly
        as it did before this step existed. Warnings name only the operation and
        the modeled AWS error code; raw provider output (which can carry account
        IDs and ARNs) is never included.
    .PARAMETER Region
        The AWS region passed to the CLI.
    .PARAMETER InvokeAws
        A scriptblock taking the AWS CLI arguments, normally from
        New-GameAgentAwsInvoker. It returns stdout and throws on a non-zero exit
        with the CLI stderr in the message.
    .PARAMETER PollSeconds
        The interval between visibility checks, normally
        $env:GBAW_DYNAMODB_KMS_POLL_SECONDS. Empty selects 3; otherwise 0 to 30.
    .PARAMETER PollAttempts
        The number of visibility checks.
    .EXAMPLE
        $invoker = New-GameAgentAwsInvoker -ProfileArgs $profileArgs -Label 'AWS KMS command'
        Initialize-GameAgentDynamoDbKmsKey -Region $Region -InvokeAws $invoker `
            -PollSeconds $env:GBAW_DYNAMODB_KMS_POLL_SECONDS
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Region,

        [Parameter(Mandatory)]
        [scriptblock]$InvokeAws,

        [AllowNull()]
        [AllowEmptyString()]
        [string]$PollSeconds,

        [ValidateRange(1, 60)]
        [int]$PollAttempts = 10
    )

    # The predefined AWS alias for the DynamoDB AWS managed key.
    $keyAlias = 'alias/aws/dynamodb'

    # Same rule as the shell helper: empty selects the default, otherwise an
    # integer of at most three digits no greater than the maximum.
    if ([string]::IsNullOrEmpty($PollSeconds)) {
        $pollDelay = 3
    } elseif ($PollSeconds -notmatch '^[0-9]{1,3}$' -or [int]$PollSeconds -gt 30) {
        throw 'GBAW_DYNAMODB_KMS_POLL_SECONDS must be an integer from 0 to 30.'
    } else {
        $pollDelay = [int]$PollSeconds
    }

    function Get-AwsErrorCode {
        param([string]$ErrorText)
        if ($ErrorText -cmatch '\(([A-Za-z0-9]+)\)') { return $Matches[1] }
        return 'unknown'
    }

    $aliasArgs = @(
        'kms', 'describe-key',
        '--key-id', $keyAlias,
        '--region', $Region,
        '--query', 'KeyMetadata.KeyId',
        '--output', 'text'
    )

    Write-GameAgentStatus "Checking the AWS managed DynamoDB key ($keyAlias)..." -Type Info

    # This call creates the AWS managed key when the Region does not have it yet.
    try {
        $keyId = ((& $InvokeAws $aliasArgs) | Out-String).Trim()
    } catch {
        $describeError = Get-AwsErrorCode $_.Exception.Message
        Write-GameAgentStatus ("Could not read $keyAlias ($describeError); continuing. Allow " +
            'kms:DescribeKey for this identity so the first deployment in a new Region creates the ' +
            'AWS managed DynamoDB key before the base stack, or run it once: ' +
            "aws kms describe-key --key-id $keyAlias --region $Region") -Type Warning
        return
    }

    # KeyMetadata.KeyId is a key UUID; accept the key ARN form too. The value is
    # echoed back to the CLI, so anything else is refused rather than passed on.
    if ($keyId -notmatch '^(arn:[a-z0-9-]+:kms:[a-z0-9-]+:[0-9]{12}:key/)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$') {
        Write-GameAgentStatus "$keyAlias did not resolve to a key ID; continuing." -Type Warning
        return
    }

    # KMS is eventually consistent: wait (bounded) until the key it just created
    # is readable by its own ID and reports Enabled, so DynamoDB's KMS validation
    # does not run against a key that is not visible yet.
    $stateArgs = @(
        'kms', 'describe-key',
        '--key-id', $keyId,
        '--region', $Region,
        '--query', 'KeyMetadata.KeyState',
        '--output', 'text'
    )
    $ready = $false
    $lastState = 'unknown'
    for ($attempt = 1; $attempt -le $PollAttempts; $attempt++) {
        try {
            $state = ((& $InvokeAws $stateArgs) | Out-String).Trim()
            if ($state -ceq 'Enabled') {
                $ready = $true
                break
            }
            $lastState = $state
        } catch {
            $lastState = Get-AwsErrorCode $_.Exception.Message
        }
        if ($attempt -lt $PollAttempts -and $pollDelay -gt 0) { Start-Sleep -Seconds $pollDelay }
    }

    if (-not $ready) {
        Write-GameAgentStatus ("The AWS managed DynamoDB key was not Enabled after $PollAttempts checks " +
            "($lastState); continuing. If the base stack rolls back on a KMS validation error, " +
            're-run the deployment.') -Type Warning
        return
    }
    Write-GameAgentStatus 'AWS managed DynamoDB key ready' -Type Success
}
