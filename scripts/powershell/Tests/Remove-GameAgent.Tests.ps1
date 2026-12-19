BeforeAll {
    $ModulePath = Join-Path $PSScriptRoot '..' 'GameAgent.psd1' | Resolve-Path
    Import-Module $ModulePath -Force

    # Synthetic identifiers only.
    $script:RuntimeArn = 'arn:aws:bedrock-agentcore:eu-west-1:123456789012:runtime/gameagentruntime-AbCdEf1234'
}

# The Region preflight must run before Step 0 (#861). These specs drive the real
# Remove-GameAgent with an offline, recording aws stub that refuses every call,
# so the first AWS call ends the run: a preflight that stops records none, and
# one that lets the teardown proceed records exactly the credentials check.
Describe 'Remove-GameAgent Region preflight' {
    BeforeEach {
        $script:AwsCalls = [System.Collections.Generic.List[string]]::new()
        function global:aws {
            $script:AwsCalls.Add(($args -join ' '))
            $global:LASTEXITCODE = 254
            return 'An error occurred (AccessDenied) offline stub'
        }
        $script:YqArn = $script:RuntimeArn
        function global:yq {
            $global:LASTEXITCODE = 0
            return $script:YqArn
        }

        Mock -ModuleName GameAgent Resolve-GameAgentProfile { @{ Profile = ''; ProfileArgs = @() } }
        Mock -ModuleName GameAgent Write-GameAgentStatus { }
        Mock -ModuleName GameAgent Write-Host { }
        Mock -ModuleName GameAgent Remove-Item { }
        Mock -ModuleName GameAgent Invoke-GameAgentKBTeardown { }
        Mock -ModuleName GameAgent Invoke-GameAgentPromptTeardown { }
    }

    AfterEach {
        Remove-Item -Path function:aws, function:yq -ErrorAction SilentlyContinue
        $global:LASTEXITCODE = 0
    }

    Context 'with a deployment state file' {
        BeforeEach {
            # The state file lives in the repository's backend directory; report
            # it present without creating it.
            Mock -ModuleName GameAgent Test-Path { $true } -ParameterFilter {
                $LiteralPath -like '*.bedrock_agentcore.yaml'
            }
        }

        It 'Stops on a Region mismatch before any AWS call or deletion' {
            { Remove-GameAgent -Force -Region 'us-west-2' } | Should -Throw '*Region mismatch - nothing was deleted*eu-west-1*'

            $script:AwsCalls | Should -HaveCount 0
            Should -Invoke -ModuleName GameAgent Remove-Item -Times 0 -Exactly
            Should -Invoke -ModuleName GameAgent Invoke-GameAgentKBTeardown -Times 0 -Exactly
            Should -Invoke -ModuleName GameAgent Invoke-GameAgentPromptTeardown -Times 0 -Exactly
        }

        It 'Stops on an unreadable state file before any AWS call' {
            function global:yq {
                $global:LASTEXITCODE = 1
                return
            }
            { Remove-GameAgent -Force -Region 'eu-west-1' } | Should -Throw '*Could not read*nothing was deleted*'
            $script:AwsCalls | Should -HaveCount 0
        }

        It 'Proceeds to the credentials check when the Regions agree' {
            { Remove-GameAgent -Force -Region 'eu-west-1' } | Should -Throw '*sts get-caller-identity*'
            $script:AwsCalls | Should -HaveCount 1
            $script:AwsCalls[0] | Should -Match '^sts get-caller-identity --region eu-west-1'
        }
    }

    Context 'without a deployment state file' {
        BeforeEach {
            Mock -ModuleName GameAgent Test-Path { $false } -ParameterFilter {
                $LiteralPath -like '*.bedrock_agentcore.yaml'
            }
        }

        It 'Proceeds to the credentials check in the given Region' {
            { Remove-GameAgent -Force -Region 'us-west-2' } | Should -Throw '*sts get-caller-identity*'
            $script:AwsCalls | Should -HaveCount 1
            $script:AwsCalls[0] | Should -Match '^sts get-caller-identity --region us-west-2'
        }
    }
}

# Outcome parity with scripts/teardown.sh (#874). These specs drive the real
# Remove-GameAgent with an offline, recording aws stub. Each call is answered by
# the first rule whose pattern matches it; a call no rule answers succeeds with
# no output. By default every stack is present and deleted, the runtime lookup
# answers ResourceNotFound, both buckets are absent and no orphan is listed.
Describe 'Remove-GameAgent outcomes' {
    BeforeAll {
        $script:MemoryId = 'gameagentruntime_mem-AbCdEf1234'
        $script:NotFound = 'An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id {0} does not exist'
        $script:Denied = 'An error occurred (AccessDeniedException) when calling the {0} operation: not authorized'

        function Add-AwsRule {
            param([string]$Match, [int]$ExitCode = 0, [string]$Output = '', [int]$FromCall = 1)
            $script:AwsRules.Insert(0, @{ Match = $Match; Exit = $ExitCode; Output = $Output; FromCall = $FromCall; Hits = 0 })
        }

        function Invoke-Teardown {
            $script:Thrown = $null
            try { Remove-GameAgent -Force -Region 'eu-west-1' }
            catch { $script:Thrown = $_.Exception.Message }
        }

        function New-KbOutcome {
            param([string]$Eks = 'deleted', [string]$Others = 'deleted')
            foreach ($kb in 'gamelift', 'eks', 'cost') {
                [pscustomobject]@{ KB = $kb; StackName = "game-agent-kb-$kb"; Outcome = $(if ($kb -eq 'eks') { $Eks } else { $Others }) }
            }
        }
    }

    BeforeEach {
        $script:SavedRegion = $env:AWS_REGION
        $script:SavedProfile = $env:AWS_PROFILE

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
        Add-AwsRule -Match '^sts get-caller-identity' -Output '123456789012'
        Add-AwsRule -Match '^s3api head-bucket' -ExitCode 254 -Output 'An error occurred (404) when calling the HeadBucket operation: Not Found'
        Add-AwsRule -Match '^bedrock-agentcore-control get-agent-runtime' -ExitCode 254 `
            -Output 'An error occurred (ResourceNotFoundException) when calling the GetAgentRuntime operation: not found'

        function global:yq {
            $global:LASTEXITCODE = 0
            if (($args -join ' ') -match 'memory_id') { return $script:MemoryId }
            return $script:RuntimeArn
        }
        $script:UvExit = 0
        function global:uv { $global:LASTEXITCODE = $script:UvExit }

        $script:StateExists = $true
        $script:KbOutcomes = @(New-KbOutcome)
        $script:Messages = [System.Collections.Generic.List[string]]::new()

        Mock -ModuleName GameAgent Resolve-GameAgentProfile { @{ Profile = ''; ProfileArgs = @() } }
        Mock -ModuleName GameAgent Write-GameAgentStatus { $script:Messages.Add($Message) }
        Mock -ModuleName GameAgent Write-Host { $script:Messages.Add("$Object") }
        Mock -ModuleName GameAgent Remove-Item { }
        Mock -ModuleName GameAgent Start-Sleep { }
        Mock -ModuleName GameAgent Invoke-GameAgentKBTeardown { foreach ($o in $script:KbOutcomes) { $Outcomes.Add($o) } }
        Mock -ModuleName GameAgent Invoke-GameAgentPromptTeardown { }
        # Step 6 finds no downloaded documentation, so it touches no real file.
        Mock -ModuleName GameAgent Test-Path { $false }
        Mock -ModuleName GameAgent Test-Path { $script:StateExists } -ParameterFilter {
            $LiteralPath -like '*.bedrock_agentcore.yaml'
        }
    }

    AfterEach {
        Remove-Item -Path function:aws, function:yq, function:uv -ErrorAction SilentlyContinue
        $global:LASTEXITCODE = 0
        $env:AWS_REGION = $script:SavedRegion
        $env:AWS_PROFILE = $script:SavedProfile
    }

    It 'Reports success and removes the state file when every resource is confirmed' {
        Invoke-Teardown

        $script:Thrown | Should -BeNullOrEmpty
        $script:Messages | Should -Contain 'Teardown completed successfully!'
        Should -Invoke -ModuleName GameAgent Remove-Item -Times 1 -Exactly -ParameterFilter {
            $LiteralPath -like '*.bedrock_agentcore.yaml'
        }
        # Orphans already DELETING are skipped rather than deleted a second time.
        $script:AwsCalls | Where-Object { $_ -like 'bedrock-agentcore-control list-*' } | ForEach-Object {
            $_ | Should -Match 'status != `DELETING`'
        }
    }

    It 'Leaves a stack whose lookup is denied in place and ends incomplete' {
        Add-AwsRule -Match '^cloudformation describe-stacks --stack-name game-agent-frontend( |$)' -ExitCode 254 `
            -Output ($script:Denied -f 'DescribeStacks')
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        $script:AwsCalls | Where-Object { $_ -match 'delete-stack --stack-name game-agent-frontend( |$)' } | Should -BeNullOrEmpty
        $script:AwsCalls | Should -Contain 'cloudformation delete-stack --stack-name game-agent-infrastructure --region eu-west-1'
        $script:Messages | Should -Contain 'Could not determine whether game-agent-frontend exists - it was left in place'
        $script:Messages | Should -Contain '   Stacks that could not be checked: game-agent-frontend'
        $script:Messages | Should -Not -Contain 'Teardown completed successfully!'
    }

    It 'Leaves the frontend network in place when its lookup is denied and ends incomplete' {
        Add-AwsRule -Match '^cloudformation describe-stacks --stack-name game-agent-frontend-network( |$)' -ExitCode 254 `
            -Output ($script:Denied -f 'DescribeStacks')
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        $script:AwsCalls | Where-Object { $_ -match 'delete-stack --stack-name game-agent-frontend-network' } | Should -BeNullOrEmpty
        $script:AwsCalls | Should -Contain 'cloudformation delete-stack --stack-name game-agent-frontend --region eu-west-1'
        $script:Messages | Should -Contain 'Could not determine whether game-agent-frontend-network exists - it was left in place'
        $script:Messages | Should -Contain '   Stacks that could not be checked: game-agent-frontend-network'
        $script:Messages | Should -Not -Contain 'Teardown completed successfully!'
    }

    It 'Keeps the state file when the destroy fails and the runtime lookup is denied' {
        $script:UvExit = 1
        Add-AwsRule -Match '^bedrock-agentcore-control get-agent-runtime' -ExitCode 254 -Output ($script:Denied -f 'GetAgentRuntime')
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        Should -Invoke -ModuleName GameAgent Remove-Item -Times 0 -Exactly -ParameterFilter {
            $LiteralPath -like '*.bedrock_agentcore.yaml'
        }
        $script:Messages | Should -Contain 'Could not verify that AgentCore Runtime gameagentruntime-AbCdEf1234 was deleted'
        $script:Messages | Should -Contain '   AgentCore Runtime: the deletion could not be confirmed.'
        $script:Messages | Should -Contain '   backend/.bedrock_agentcore.yaml was kept so the teardown can be retried.'
    }

    It 'Counts a denied runtime lookup after a successful destroy as deleted, as the bash teardown does' {
        Add-AwsRule -Match '^bedrock-agentcore-control get-agent-runtime' -ExitCode 254 -Output ($script:Denied -f 'GetAgentRuntime')
        Invoke-Teardown

        $script:Thrown | Should -BeNullOrEmpty
        $script:Messages | Should -Contain 'AgentCore Runtime deleted'
    }

    It 'Reports a runtime that still answers after the wait as not deleted' {
        Add-AwsRule -Match '^bedrock-agentcore-control get-agent-runtime' -Output '{"status": "DELETING"}'
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        Should -Invoke -ModuleName GameAgent Start-Sleep -Times 30 -Exactly
        $script:Messages | Should -Contain 'Runtime deletion timeout after 300s'
        Should -Invoke -ModuleName GameAgent Remove-Item -Times 0 -Exactly -ParameterFilter {
            $LiteralPath -like '*.bedrock_agentcore.yaml'
        }
    }

    It 'Keeps the state file when the Memory deletion is denied, without retrying it as an orphan' {
        Add-AwsRule -Match "^bedrock-agentcore-control delete-memory --memory-id $script:MemoryId" -ExitCode 254 `
            -Output ($script:Denied -f 'DeleteMemory')
        Add-AwsRule -Match '^bedrock-agentcore-control list-memories' -Output $script:MemoryId
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        @($script:AwsCalls | Where-Object { $_ -like 'bedrock-agentcore-control delete-memory*' }) | Should -HaveCount 1
        $script:Messages | Should -Not -Contain 'Memory already deleted or not found'
        $script:Messages | Should -Contain "     - AgentCore Memory $script:MemoryId"
        Should -Invoke -ModuleName GameAgent Remove-Item -Times 0 -Exactly -ParameterFilter {
            $LiteralPath -like '*.bedrock_agentcore.yaml'
        }
    }

    It 'Counts a Memory that is already gone as deleted' {
        Add-AwsRule -Match '^bedrock-agentcore-control delete-memory' -ExitCode 254 `
            -Output 'An error occurred (ResourceNotFoundException) when calling the DeleteMemory operation: not found'
        Invoke-Teardown

        $script:Thrown | Should -BeNullOrEmpty
        $script:Messages | Should -Contain "AgentCore Memory $script:MemoryId was already deleted"
    }

    It 'Ends incomplete when an orphan listing fails' {
        Add-AwsRule -Match '^bedrock-agentcore-control list-agent-runtimes' -ExitCode 254 -Output ($script:Denied -f 'ListAgentRuntimes')
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        $script:Messages | Should -Contain '   Orphaned AgentCore runtimes could not be listed, so they were not checked.'
        $script:Messages | Should -Not -Contain 'Teardown completed successfully!'
    }

    It 'Ends incomplete when an orphan deletion fails' {
        Add-AwsRule -Match '^bedrock-agentcore-control list-agent-runtimes' -Output 'gameagentruntime-Orphan0001'
        Add-AwsRule -Match '^bedrock-agentcore-control delete-agent-runtime --agent-runtime-id gameagentruntime-Orphan0001' `
            -ExitCode 254 -Output 'An error occurred (ConflictException) when calling the DeleteAgentRuntime operation: busy'
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        $script:Messages | Should -Contain '     - orphaned AgentCore Runtime gameagentruntime-Orphan0001'
    }

    It 'Counts an unconfirmed Knowledge Base stack as unchecked' {
        $script:KbOutcomes = @(New-KbOutcome -Eks 'unknown')
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        $script:Messages | Should -Contain '   Stacks that could not be checked: game-agent-kb-eks'
    }

    It 'Carries on after the Knowledge Base helper fails, then ends incomplete' {
        Mock -ModuleName GameAgent Invoke-GameAgentKBTeardown { throw 'synthetic helper failure' }
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        $script:AwsCalls | Should -Contain 'cloudformation delete-stack --stack-name game-agent-infrastructure --region eu-west-1'
        $script:Messages | Should -Contain '   Knowledge Base teardown: synthetic helper failure'
    }

    It 'Still names the Knowledge Base stacks the helper reached before it failed' {
        Mock -ModuleName GameAgent Invoke-GameAgentKBTeardown {
            $Outcomes.Add([pscustomobject]@{ KB = 'gamelift'; StackName = 'game-agent-kb-gamelift'; Outcome = 'deleted' })
            throw 'synthetic helper failure'
        }
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        $script:Messages | Where-Object { $_ -like '   Stacks deleted:*' } | Should -Match 'game-agent-kb-gamelift'
    }

    It 'Reports a deployment state with no stack found as incomplete' {
        Add-AwsRule -Match '^cloudformation describe-stacks' -ExitCode 254 -Output ($script:NotFound -f 'game-agent-frontend')
        $script:KbOutcomes = @(New-KbOutcome -Eks 'missing' -Others 'missing')
        Invoke-Teardown

        $script:Thrown | Should -Match 'Teardown incomplete'
        $script:Messages | Should -Contain '   No Game Agent stack was found in eu-west-1.'
    }

    It 'Reports nothing to tear down without a state file or any stack' {
        $script:StateExists = $false
        Add-AwsRule -Match '^cloudformation describe-stacks' -ExitCode 254 -Output ($script:NotFound -f 'game-agent-frontend')
        $script:KbOutcomes = @(New-KbOutcome -Eks 'missing' -Others 'missing')
        Invoke-Teardown

        $script:Thrown | Should -BeNullOrEmpty
        $script:Messages | Should -Contain 'Nothing to tear down: no Game Agent stack was found in eu-west-1'
        $script:AwsCalls | Where-Object { $_ -like 'bedrock-agentcore-control delete-*' } | Should -BeNullOrEmpty
    }
}
