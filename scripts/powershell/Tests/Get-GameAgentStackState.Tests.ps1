BeforeAll {
    . (Join-Path $PSScriptRoot '..' 'Private' 'Get-GameAgentStackState.ps1' | Resolve-Path)

    # Offline aws: records each call and answers with the configured exit status
    # and output.
    function Set-TestAws {
        param([int]$ExitCode = 0, [string]$Output = '')
        $script:AwsExit = $ExitCode
        $script:AwsOutput = $Output
        $script:AwsCalls = [System.Collections.Generic.List[string]]::new()
        function global:aws {
            $script:AwsCalls.Add(($args -join ' '))
            $global:LASTEXITCODE = $script:AwsExit
            return $script:AwsOutput
        }
    }
}

Describe 'Get-GameAgentStackState' {
    AfterEach {
        Remove-Item -Path function:aws -ErrorAction SilentlyContinue
        $global:LASTEXITCODE = 0
    }

    It 'Reports a stack that describe-stacks finds as present' {
        Set-TestAws -Output '{"Stacks": []}'
        $result = Get-GameAgentStackState -StackName 'game-agent-frontend' -Region 'eu-west-1' -ProfileArgs @('--profile', 'example')

        $result.State | Should -Be 'present'
        $script:AwsCalls[0] | Should -Be 'cloudformation describe-stacks --stack-name game-agent-frontend --region eu-west-1 --profile example'
    }

    It 'Reports a stack as absent only on the stack-does-not-exist ValidationError' {
        Set-TestAws -ExitCode 254 -Output 'An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id game-agent-frontend does not exist'
        (Get-GameAgentStackState -StackName 'game-agent-frontend' -Region 'eu-west-1').State | Should -Be 'absent'
    }

    It 'Reports an AccessDenied lookup as unknown, with the first line of the message' {
        Set-TestAws -ExitCode 254 -Output "`nAn error occurred (AccessDenied) when calling the DescribeStacks operation: denied`nsecond line"
        $result = Get-GameAgentStackState -StackName 'game-agent-frontend' -Region 'eu-west-1'

        $result.State | Should -Be 'unknown'
        $result.Error | Should -Be 'An error occurred (AccessDenied) when calling the DescribeStacks operation: denied'
    }

    It 'Reports a throttled lookup as unknown' {
        Set-TestAws -ExitCode 254 -Output 'An error occurred (Throttling) when calling the DescribeStacks operation: Rate exceeded'
        (Get-GameAgentStackState -StackName 'game-agent-frontend' -Region 'eu-west-1').State | Should -Be 'unknown'
    }

    It 'Reports a ValidationError that is not does-not-exist as unknown' {
        Set-TestAws -ExitCode 254 -Output 'An error occurred (ValidationError) when calling the DescribeStacks operation: 1 validation error detected'
        (Get-GameAgentStackState -StackName 'game-agent-frontend' -Region 'eu-west-1').State | Should -Be 'unknown'
    }
}
