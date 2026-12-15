BeforeAll {
    foreach ($file in 'Write-GameAgentStatus.ps1', 'Get-GameAgentStackState.ps1', 'Invoke-GameAgentKBTeardown.ps1') {
        . (Join-Path $PSScriptRoot '..' 'Private' $file | Resolve-Path)
    }

    $script:NotFound = 'An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id {0} does not exist'
    $script:Denied = 'An error occurred (AccessDenied) when calling the DescribeStacks operation: not authorized'

    # Offline aws: each call is recorded and answered by the first rule whose
    # pattern matches it. A rule with -FromCall N answers only from the Nth call
    # it matches. A call no rule answers succeeds with no output, so by default
    # every stack is present and every deletion completes.
    function Add-AwsRule {
        param([string]$Match, [int]$ExitCode = 0, [string]$Output = '', [int]$FromCall = 1)
        $script:AwsRules.Insert(0, @{ Match = $Match; Exit = $ExitCode; Output = $Output; FromCall = $FromCall; Hits = 0 })
    }
}

Describe 'Invoke-GameAgentKBTeardown' {
    BeforeEach {
        $script:AwsCalls = [System.Collections.Generic.List[string]]::new()
        $script:AwsRules = [System.Collections.Generic.List[hashtable]]::new()
        function global:aws {
            $call = $args -join ' '
            $script:AwsCalls.Add($call)
            foreach ($rule in $script:AwsRules) {
                if ($call -notmatch $rule.Match) { continue }
                $rule.Hits++
                if ($rule.Hits -lt $rule.FromCall) { continue }
                $global:LASTEXITCODE = $rule.Exit
                return $rule.Output
            }
            $global:LASTEXITCODE = 0
            return ''
        }

        $script:Messages = [System.Collections.Generic.List[string]]::new()
        Mock Write-GameAgentStatus { $script:Messages.Add($Message) }
        Mock Write-Host { $script:Messages.Add("$Object") }

        # Synthetic identifiers only.
        $script:EnvFile = Join-Path $TestDrive '.env.local'
        Set-Content -LiteralPath $script:EnvFile -Value @(
            'GBAW_GAMELIFT_KB_ID=KBGAMELIFT1'
            'GBAW_EKS_KB_ID=KBEKS00001'
            'GBAW_COST_KB_ID=KBCOST0001'
            'GAMELIFT_KB_ID=KBLEGACY01'
            'KNOWLEDGE_BASE_ID=KBLEGACY02'
            'GBAW_GAMELIFT_PROMPT_ARN=arn:aws:bedrock:eu-west-1:123456789012:prompt/EXAMPLE'
        )
    }

    AfterEach {
        Remove-Item -Path function:aws -ErrorAction SilentlyContinue
        $global:LASTEXITCODE = 0
    }

    It 'Reports every stack deleted and removes both forms of every Knowledge Base ID' {
        $outcomes = Invoke-GameAgentKBTeardown -Region 'eu-west-1' -EnvFile $script:EnvFile

        $outcomes | ForEach-Object Outcome | Should -Be @('deleted', 'deleted', 'deleted')
        $outcomes | ForEach-Object StackName | Should -Be @('game-agent-kb-gamelift', 'game-agent-kb-eks', 'game-agent-kb-cost')
        Get-Content -LiteralPath $script:EnvFile | Should -Be @('GBAW_GAMELIFT_PROMPT_ARN=arn:aws:bedrock:eu-west-1:123456789012:prompt/EXAMPLE')
        $script:Messages | Should -Contain 'All Knowledge Bases torn down'
    }

    It 'Reports a stack that does not exist as missing and removes its ID' {
        Add-AwsRule -Match 'describe-stacks --stack-name game-agent-kb-eks' -ExitCode 254 -Output ($script:NotFound -f 'game-agent-kb-eks')
        $outcomes = Invoke-GameAgentKBTeardown -Region 'eu-west-1' -EnvFile $script:EnvFile

        ($outcomes | Where-Object KB -eq 'eks').Outcome | Should -Be 'missing'
        $script:AwsCalls | Should -Not -Contain 'cloudformation delete-stack --stack-name game-agent-kb-eks --region eu-west-1'
        Get-Content -LiteralPath $script:EnvFile | Should -Not -Contain 'GBAW_EKS_KB_ID=KBEKS00001'
        $script:Messages | Should -Contain 'All Knowledge Bases torn down'
    }

    It 'Leaves a stack whose lookup is denied in place, keeps its ID and reports the teardown incomplete' {
        Add-AwsRule -Match 'describe-stacks --stack-name game-agent-kb-eks' -ExitCode 254 -Output $script:Denied
        $outcomes = Invoke-GameAgentKBTeardown -Region 'eu-west-1' -EnvFile $script:EnvFile

        ($outcomes | Where-Object KB -eq 'eks').Outcome | Should -Be 'unknown'
        ($outcomes | Where-Object KB -eq 'cost').Outcome | Should -Be 'deleted'
        $script:AwsCalls | Where-Object { $_ -match 'delete-stack --stack-name game-agent-kb-eks' } | Should -BeNullOrEmpty

        $remaining = Get-Content -LiteralPath $script:EnvFile
        $remaining | Should -Contain 'GBAW_EKS_KB_ID=KBEKS00001'
        $remaining | Should -Contain 'KNOWLEDGE_BASE_ID=KBLEGACY02'
        $remaining | Should -Not -Contain 'GBAW_COST_KB_ID=KBCOST0001'
        $remaining | Should -Not -Contain 'GAMELIFT_KB_ID=KBLEGACY01'

        $script:Messages | Should -Contain 'Could not determine whether game-agent-kb-eks exists - it was left in place'
        $script:Messages | Should -Contain 'Knowledge Base teardown is incomplete!'
        $script:Messages | Should -Not -Contain 'All Knowledge Bases torn down'
    }

    It 'Counts a failed wait as deleted when the re-check says the stack does not exist' {
        Add-AwsRule -Match 'wait stack-delete-complete --stack-name game-agent-kb-cost' -ExitCode 255 -Output 'Waiter StackDeleteComplete failed'
        # The first lookup finds the stack; the re-check after the wait does not.
        Add-AwsRule -Match '^cloudformation describe-stacks --stack-name game-agent-kb-cost --region eu-west-1$' `
            -ExitCode 254 -Output ($script:NotFound -f 'game-agent-kb-cost') -FromCall 2

        $outcomes = Invoke-GameAgentKBTeardown -Region 'eu-west-1' -EnvFile $script:EnvFile

        ($outcomes | Where-Object KB -eq 'cost').Outcome | Should -Be 'deleted'
        $script:Messages | Should -Contain 'cost KB torn down (verified)'
        $script:Messages | Should -Contain 'All Knowledge Bases torn down'
    }

    It 'Counts a failed wait as unknown when the stack still exists' {
        Add-AwsRule -Match 'wait stack-delete-complete --stack-name game-agent-kb-cost' -ExitCode 255 -Output 'Waiter StackDeleteComplete failed'
        $outcomes = Invoke-GameAgentKBTeardown -Region 'eu-west-1' -EnvFile $script:EnvFile

        ($outcomes | Where-Object KB -eq 'cost').Outcome | Should -Be 'unknown'
        Get-Content -LiteralPath $script:EnvFile | Should -Contain 'GBAW_COST_KB_ID=KBCOST0001'
        $script:Messages | Should -Contain 'cost KB stack deletion failed - stack still exists!'
        $script:Messages | Should -Not -Contain 'cost KB torn down'
        $script:Messages | Should -Contain 'Knowledge Base teardown is incomplete!'
    }

    It 'Counts a failed wait as unknown when the re-check is denied' {
        Add-AwsRule -Match 'wait stack-delete-complete --stack-name game-agent-kb-cost' -ExitCode 255 -Output 'Waiter StackDeleteComplete failed'
        Add-AwsRule -Match '^cloudformation describe-stacks --stack-name game-agent-kb-cost --region eu-west-1$' `
            -ExitCode 254 -Output $script:Denied -FromCall 2

        $outcomes = Invoke-GameAgentKBTeardown -Region 'eu-west-1' -EnvFile $script:EnvFile

        ($outcomes | Where-Object KB -eq 'cost').Outcome | Should -Be 'unknown'
        $script:Messages | Should -Contain 'Could not verify that game-agent-kb-cost was deleted - it was not recorded as deleted'
        $script:Messages | Should -Contain 'Knowledge Base teardown is incomplete!'
    }

    It 'Adds each outcome to -Outcomes as it goes, so an unexpected error keeps the earlier ones' {
        Mock Write-GameAgentStatus {
            if ($Message -eq 'Deleting eks KB stack...') { throw 'synthetic failure' }
            $script:Messages.Add($Message)
        }
        $collected = [System.Collections.Generic.List[object]]::new()

        { Invoke-GameAgentKBTeardown -Region 'eu-west-1' -EnvFile $script:EnvFile -Outcomes $collected } |
            Should -Throw '*synthetic failure*'
        $collected | ForEach-Object StackName | Should -Be @('game-agent-kb-gamelift')
        $collected[0].Outcome | Should -Be 'deleted'
    }
}
