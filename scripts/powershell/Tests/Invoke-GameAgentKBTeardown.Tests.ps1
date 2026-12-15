BeforeAll {
    $script:HelperPath = (Join-Path $PSScriptRoot '..' 'Private' 'Invoke-GameAgentKBTeardown.ps1' | Resolve-Path).Path

    # Synthetic identifiers only.
    $script:GameLiftId = 'gameliftkb01'
    $script:EksId = 'ekskb01'
    $script:CostId = 'costkb01'
    $script:LegacyId = 'legacykb01'
    # Lines no Knowledge Base owns: another helper's entry, a setting, and a name
    # that merely ends with one of the Knowledge Base names.
    $script:UnrelatedLines = @(
        'AWS_REGION=us-west-2'
        'GBAW_ORCHESTRATOR_PROMPT_ARN=arn:aws:bedrock:us-west-2:123456789012:prompt/ABCDEF1234'
        'GBAW_LEGACY_GAMELIFT_KB_ID=notthisone01'
    )

    # Offline aws. A stack exists only while it is listed in $ExistingStacks, the
    # stub's stacks carry no outputs so the DocumentBucketName query answers
    # nothing, and a stack in $WaitFailStacks fails its delete wait the way the
    # waiter does when the deletion is not confirmed.
    function Set-KBTeardownAwsMock {
        param([string[]]$ExistingStacks = @(), [string[]]$WaitFailStacks = @())
        $existingLocal = $ExistingStacks
        $waitFailLocal = $WaitFailStacks

        $mock = {
            $argList = @($args | ForEach-Object { "$_" })
            $stack = ''
            for ($i = 2; $i -lt $argList.Count - 1; $i++) {
                if ($argList[$i] -eq '--stack-name') { $stack = $argList[$i + 1] }
            }

            switch ("$($argList[0]) $($argList[1])") {
                'cloudformation describe-stacks' {
                    if ($existingLocal -notcontains $stack) {
                        $global:LASTEXITCODE = 254
                        return
                    }
                    $global:LASTEXITCODE = 0
                    if ($argList -contains '--query') { return '' }
                    return 'CREATE_COMPLETE'
                }
                'cloudformation wait' {
                    if ($waitFailLocal -contains $stack) {
                        $global:LASTEXITCODE = 255
                        return
                    }
                }
            }
            $global:LASTEXITCODE = 0
        }.GetNewClosure()

        Set-Item -Path function:global:aws -Value $mock
    }
}

# Invoke-GameAgentKBDeploy writes GBAW_GAMELIFT_KB_ID, GBAW_EKS_KB_ID and
# GBAW_COST_KB_ID, and the backend reads those names, so a teardown that removed
# only the unprefixed ones left the backend pointed at deleted Knowledge Bases
# (#876). The IDs of a stack this run could not confirm gone stay behind, so a
# retry still has them (#872, #874).
Describe 'Invoke-GameAgentKBTeardown cleaning backend/.env.local' {
    BeforeAll {
        # Run a copy of the helper from a throwaway tree: it resolves
        # backend/.env.local from its own location, so the copy edits the test
        # tree and never this repository's file.
        $privateDir = New-Item -ItemType Directory -Force -Path (Join-Path $TestDrive 'scripts' 'powershell' 'Private')
        $backendDir = New-Item -ItemType Directory -Force -Path (Join-Path $TestDrive 'backend')
        $script:EnvFile = Join-Path $backendDir.FullName '.env.local'
        $helperCopy = Join-Path $privateDir.FullName 'Invoke-GameAgentKBTeardown.ps1'
        Copy-Item -LiteralPath $script:HelperPath -Destination $helperCopy -Force
        . $helperCopy
    }

    BeforeEach {
        $script:Messages = [System.Collections.Generic.List[string]]::new()
        function global:Write-GameAgentStatus {
            param([Parameter(Position = 0)][string]$Message, [string]$Type)
            $script:Messages.Add($Message)
        }
        Set-KBTeardownAwsMock
        $global:LASTEXITCODE = 0
    }

    AfterEach {
        Remove-Item -Path function:aws, function:Write-GameAgentStatus -ErrorAction SilentlyContinue
        $global:LASTEXITCODE = 0
    }

    It 'Removes the GBAW_-prefixed IDs the deploy writes' {
        Set-Content -LiteralPath $script:EnvFile -Value (@(
                "GBAW_GAMELIFT_KB_ID=$script:GameLiftId"
                "GBAW_EKS_KB_ID=$script:EksId"
                "GBAW_COST_KB_ID=$script:CostId"
                "GBAW_KNOWLEDGE_BASE_ID=$script:LegacyId"
            ) + $script:UnrelatedLines)

        Invoke-GameAgentKBTeardown -Region 'us-west-2' -ProfileArgs @() | Out-Null

        $lines = @(Get-Content -LiteralPath $script:EnvFile)
        $lines.Count | Should -Be $script:UnrelatedLines.Count
        foreach ($line in $script:UnrelatedLines) { $lines | Should -Contain $line }
        $script:Messages | Should -Contain 'All Knowledge Bases torn down'
        # The IDs are removed, never reported.
        $reported = $script:Messages -join "`n"
        foreach ($id in @($script:GameLiftId, $script:EksId, $script:CostId, $script:LegacyId)) {
            $reported | Should -Not -Match $id
        }
    }

    It 'Removes the unprefixed IDs as well' {
        Set-Content -LiteralPath $script:EnvFile -Value (@(
                "GAMELIFT_KB_ID=$script:GameLiftId"
                "EKS_KB_ID=$script:EksId"
                "COST_KB_ID=$script:CostId"
                "KNOWLEDGE_BASE_ID=$script:LegacyId"
            ) + $script:UnrelatedLines)

        Invoke-GameAgentKBTeardown -Region 'us-west-2' -ProfileArgs @() | Out-Null

        $lines = @(Get-Content -LiteralPath $script:EnvFile)
        $lines.Count | Should -Be $script:UnrelatedLines.Count
        foreach ($line in $script:UnrelatedLines) { $lines | Should -Contain $line }
    }

    It 'Keeps the ID of a Knowledge Base whose deletion was not confirmed' {
        Set-KBTeardownAwsMock `
            -ExistingStacks @('game-agent-kb-gamelift', 'game-agent-kb-eks', 'game-agent-kb-cost') `
            -WaitFailStacks @('game-agent-kb-eks')
        Set-Content -LiteralPath $script:EnvFile -Value (@(
                "GBAW_GAMELIFT_KB_ID=$script:GameLiftId"
                "GBAW_EKS_KB_ID=$script:EksId"
                "EKS_KB_ID=$script:EksId"
                "GBAW_COST_KB_ID=$script:CostId"
                "KNOWLEDGE_BASE_ID=$script:LegacyId"
            ) + $script:UnrelatedLines)

        Invoke-GameAgentKBTeardown -Region 'us-west-2' -ProfileArgs @() | Out-Null

        $lines = @(Get-Content -LiteralPath $script:EnvFile)
        $lines | Should -Contain "GBAW_EKS_KB_ID=$script:EksId"
        $lines | Should -Contain "EKS_KB_ID=$script:EksId"
        # The legacy name belongs to no one stack, so it stays while a stack is
        # unaccounted for.
        $lines | Should -Contain "KNOWLEDGE_BASE_ID=$script:LegacyId"
        $lines | Should -Not -Contain "GBAW_GAMELIFT_KB_ID=$script:GameLiftId"
        $lines | Should -Not -Contain "GBAW_COST_KB_ID=$script:CostId"

        $reported = $script:Messages -join "`n"
        $reported | Should -Match 'Could not confirm that game-agent-kb-eks was deleted'
        $reported | Should -Match 'stacks not confirmed deleted: game-agent-kb-eks'
        $script:Messages | Should -Not -Contain 'All Knowledge Bases torn down'
        $script:Messages | Should -Not -Contain 'eks KB torn down'
    }

    It 'Leaves the file alone when no deletion was confirmed' {
        $stacks = @('game-agent-kb-gamelift', 'game-agent-kb-eks', 'game-agent-kb-cost')
        Set-KBTeardownAwsMock -ExistingStacks $stacks -WaitFailStacks $stacks
        $written = @(
            "GBAW_GAMELIFT_KB_ID=$script:GameLiftId"
            "GBAW_EKS_KB_ID=$script:EksId"
            "GBAW_COST_KB_ID=$script:CostId"
        ) + $script:UnrelatedLines
        Set-Content -LiteralPath $script:EnvFile -Value $written

        Invoke-GameAgentKBTeardown -Region 'us-west-2' -ProfileArgs @() | Out-Null

        $lines = @(Get-Content -LiteralPath $script:EnvFile)
        $lines.Count | Should -Be $written.Count
        foreach ($line in $written) { $lines | Should -Contain $line }
    }
}
