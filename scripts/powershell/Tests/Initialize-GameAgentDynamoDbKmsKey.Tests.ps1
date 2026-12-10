BeforeAll {
    . (Join-Path $PSScriptRoot '..' 'Private' 'Initialize-GameAgentDynamoDbKmsKey.ps1' | Resolve-Path)

    $script:StatusMessages = [System.Collections.Generic.List[string]]::new()
    function Write-GameAgentStatus {
        param([string]$Message, [string]$Type)
        $script:StatusMessages.Add("$Type`: $Message")
    }

    # Record waits instead of sleeping.
    $script:Sleeps = [System.Collections.Generic.List[int]]::new()
    function Start-Sleep {
        param([int]$Seconds)
        $script:Sleeps.Add($Seconds)
    }

    $script:Alias = 'alias/aws/dynamodb'
    $script:KeyId = '1234abcd-12ab-34cd-56ef-1234567890ab'
    $script:SyntheticArn = "arn:aws:kms:us-west-2:123456789012:key/$script:KeyId"
    $script:NotFound = "An error occurred (NotFoundException) when calling the DescribeKey operation: Key '$script:SyntheticArn' does not exist"
    $script:AccessDenied = "An error occurred (AccessDeniedException) when calling the DescribeKey operation: User: $script:SyntheticArn is not authorized to perform: kms:DescribeKey"

    # Builds a stateful fake over synthetic KMS state. It answers only the two
    # calls the function is expected to send, with the expected arguments, and
    # throws on any other call so a changed request fails the spec. -Replies
    # answers the by-key-id polls in order; the last reply repeats, so a
    # one-element list answers every poll.
    function New-TestKmsInvoker {
        param(
            [string]$AliasError = '',
            [string]$AliasKeyId = $script:KeyId,
            [object[]]$Replies = @(@{ State = 'Enabled' }),
            [System.Collections.Generic.List[string]]$Calls
        )

        $state = @{ Index = 0 }
        $expectedAlias = "kms describe-key --key-id $script:Alias --region us-west-2 --query KeyMetadata.KeyId --output text"
        $expectedState = "kms describe-key --key-id $AliasKeyId --region us-west-2 --query KeyMetadata.KeyState --output text"

        return {
            param([string[]]$AwsArgs)
            $joined = $AwsArgs -join ' '
            # Record which key reference each call asked about.
            $Calls.Add($AwsArgs[([Array]::IndexOf($AwsArgs, '--key-id') + 1)])

            switch ($joined) {
                $expectedAlias {
                    if ($AliasError) { throw "AWS KMS command failed: $AliasError" }
                    return $AliasKeyId
                }
                $expectedState {
                    $reply = $Replies[[Math]::Min($state.Index, $Replies.Count - 1)]
                    $state.Index++
                    if ($reply.Error) { throw "AWS KMS command failed: $($reply.Error)" }
                    return $reply.State
                }
                default { throw "Unexpected AWS call: $joined" }
            }
        }.GetNewClosure()
    }

    function Invoke-TestDynamoDbKmsKey {
        param([scriptblock]$InvokeAws, [string]$PollSeconds = '0')
        Initialize-GameAgentDynamoDbKmsKey `
            -Region 'us-west-2' `
            -InvokeAws $InvokeAws `
            -PollSeconds $PollSeconds
    }

    function Get-StatusText {
        return ($script:StatusMessages -join "`n")
    }
}

Describe 'Initialize-GameAgentDynamoDbKmsKey' {
    BeforeEach {
        $script:StatusMessages.Clear()
        $script:Sleeps.Clear()
    }

    It 'Describes the alias first, so KMS creates the AWS managed key' {
        $calls = [System.Collections.Generic.List[string]]::new()
        $invokeAws = New-TestKmsInvoker -Calls $calls

        Invoke-TestDynamoDbKmsKey -InvokeAws $invokeAws -PollSeconds '3'

        # The alias read creates the key; the key's own ID confirms it is readable.
        ($calls -join ',') | Should -Be "$script:Alias,$script:KeyId"
        # An already-available key costs no wait.
        $script:Sleeps | Should -HaveCount 0
        $script:StatusMessages | Should -Contain 'Success: AWS managed DynamoDB key ready'
    }

    It 'Polls a key that is not visible yet until it reports Enabled' {
        $calls = [System.Collections.Generic.List[string]]::new()
        $invokeAws = New-TestKmsInvoker -Calls $calls -Replies @(
            @{ Error = $script:NotFound },
            @{ Error = $script:NotFound },
            @{ State = 'Enabled' }
        )

        Invoke-TestDynamoDbKmsKey -InvokeAws $invokeAws -PollSeconds '2'

        ($calls -join ',') | Should -Be "$script:Alias,$script:KeyId,$script:KeyId,$script:KeyId"
        $script:Sleeps | Should -Be @(2, 2)
        $script:StatusMessages | Should -Contain 'Success: AWS managed DynamoDB key ready'
    }

    It 'Accepts a key ARN from the alias read' {
        $calls = [System.Collections.Generic.List[string]]::new()
        $invokeAws = New-TestKmsInvoker -Calls $calls -AliasKeyId $script:SyntheticArn

        Invoke-TestDynamoDbKmsKey -InvokeAws $invokeAws

        ($calls -join ',') | Should -Be "$script:Alias,$script:SyntheticArn"
        $script:StatusMessages | Should -Contain 'Success: AWS managed DynamoDB key ready'
    }

    It 'Warns and continues when the alias read is denied, without polling' {
        $calls = [System.Collections.Generic.List[string]]::new()
        $invokeAws = New-TestKmsInvoker -Calls $calls -AliasError $script:AccessDenied

        # Best effort: a deployment that worked before this step must keep working.
        { Invoke-TestDynamoDbKmsKey -InvokeAws $invokeAws -PollSeconds '3' } | Should -Not -Throw

        ($calls -join ',') | Should -Be $script:Alias
        $script:Sleeps | Should -HaveCount 0
        Get-StatusText | Should -BeLike "*Warning: Could not read $script:Alias (AccessDeniedException); continuing.*"
        Get-StatusText | Should -BeLike '*Allow kms:DescribeKey for this identity*'
        # The thrown CLI text can carry an account ID or ARN; it must not be echoed.
        Get-StatusText | Should -Not -BeLike "*$script:SyntheticArn*"
        Get-StatusText | Should -Not -BeLike '*key ready*'
    }

    It 'Warns and continues when the key never reports Enabled' {
        $calls = [System.Collections.Generic.List[string]]::new()
        $invokeAws = New-TestKmsInvoker -Calls $calls -Replies @(@{ Error = $script:NotFound })

        { Invoke-TestDynamoDbKmsKey -InvokeAws $invokeAws -PollSeconds '3' } | Should -Not -Throw

        # Ten checks, nine waits between them: at most ~27s, inside the ~30s budget.
        $calls | Should -HaveCount 11
        $script:Sleeps | Should -HaveCount 9
        Get-StatusText | Should -BeLike '*not Enabled after 10 checks (NotFoundException); continuing*'
        Get-StatusText | Should -Not -BeLike "*$script:SyntheticArn*"
        Get-StatusText | Should -Not -BeLike '*key ready*'
    }

    It 'Reports a key state other than Enabled and continues' {
        $calls = [System.Collections.Generic.List[string]]::new()
        $invokeAws = New-TestKmsInvoker -Calls $calls -Replies @(@{ State = 'PendingDeletion' })

        { Invoke-TestDynamoDbKmsKey -InvokeAws $invokeAws } | Should -Not -Throw

        Get-StatusText | Should -BeLike '*not Enabled after 10 checks (PendingDeletion)*'
    }

    It 'Never passes an alias read that is not a key ID back to the CLI' {
        foreach ($value in @('', 'None', 'alias/aws/dynamodb', '$(id)', '1234abcd-12ab-34cd-56ef')) {
            $script:StatusMessages.Clear()
            $calls = [System.Collections.Generic.List[string]]::new()
            $invokeAws = New-TestKmsInvoker -Calls $calls -AliasKeyId $value

            { Invoke-TestDynamoDbKmsKey -InvokeAws $invokeAws } | Should -Not -Throw

            ($calls -join ',') | Should -Be $script:Alias
            Get-StatusText | Should -BeLike "*Warning: $script:Alias did not resolve to a key ID; continuing.*"
        }
    }

    It 'Refuses an invalid poll interval before any call' {
        foreach ($value in @('31', '-1', 'abc', '1.5', ' 5', '1000')) {
            $calls = [System.Collections.Generic.List[string]]::new()
            $invokeAws = New-TestKmsInvoker -Calls $calls

            { Invoke-TestDynamoDbKmsKey -InvokeAws $invokeAws -PollSeconds $value } |
                Should -Throw '*GBAW_DYNAMODB_KMS_POLL_SECONDS must be an integer from 0 to 30*'

            $calls | Should -HaveCount 0
        }
    }

    It 'Defaults the poll interval to 3 seconds' {
        $calls = [System.Collections.Generic.List[string]]::new()
        $invokeAws = New-TestKmsInvoker -Calls $calls -Replies @(
            @{ Error = $script:NotFound },
            @{ State = 'Enabled' }
        )

        Initialize-GameAgentDynamoDbKmsKey -Region 'us-west-2' -InvokeAws $invokeAws -PollSeconds ''

        $script:Sleeps | Should -Be @(3)
    }
}
