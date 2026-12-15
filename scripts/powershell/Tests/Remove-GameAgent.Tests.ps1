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
