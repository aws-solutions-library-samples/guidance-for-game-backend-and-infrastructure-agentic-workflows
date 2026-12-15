BeforeAll {
    . (Join-Path $PSScriptRoot '..' 'Private' 'Assert-GameAgentTeardownRegion.ps1' | Resolve-Path)

    # Synthetic identifiers only.
    $script:RuntimeArn = 'arn:aws:bedrock-agentcore:eu-west-1:123456789012:runtime/gameagentruntime-AbCdEf1234'

    # Offline yq: `yq eval <expression> <file>` answers the configured ARN, or
    # fails the way yq does on a file it cannot parse.
    function Set-TestYq {
        param([string]$Arn = 'null', [int]$ExitCode = 0)
        $script:YqArn = $Arn
        $script:YqExit = $ExitCode
        $script:YqCalls = [System.Collections.Generic.List[string]]::new()
        function global:yq {
            $script:YqCalls.Add(($args -join ' '))
            if ($script:YqExit -ne 0) {
                Write-Error "Error: bad file $($args[2]): yaml: line 2: could not find expected ':'" -ErrorAction Continue
                $global:LASTEXITCODE = $script:YqExit
                return
            }
            $global:LASTEXITCODE = 0
            return $script:YqArn
        }
    }
}

Describe 'Assert-GameAgentTeardownRegion' {
    BeforeEach {
        $script:StatePath = Join-Path $TestDrive '.bedrock_agentcore.yaml'
        Set-Content -LiteralPath $script:StatePath -Value "agents:`n  gameagentruntime: {}"
    }

    AfterEach {
        Remove-Item -Path function:yq -ErrorAction SilentlyContinue
        $global:LASTEXITCODE = 0
    }

    It 'Stops on a Region mismatch, naming both Regions and the re-run command' {
        Set-TestYq -Arn $script:RuntimeArn
        $thrown = $null
        try { Assert-GameAgentTeardownRegion -StatePath $script:StatePath -Region 'us-west-2' }
        catch { $thrown = $_.Exception.Message }

        $thrown | Should -Match 'Region mismatch - nothing was deleted'
        $thrown | Should -Match 'records a deployment in eu-west-1'
        $thrown | Should -Match 'targets us-west-2'
        $thrown | Should -Match 'Remove-GameAgent -Region eu-west-1'
        Test-Path -LiteralPath $script:StatePath | Should -BeTrue
    }

    It 'Proceeds and returns the Region when the state agrees' {
        Set-TestYq -Arn $script:RuntimeArn
        Assert-GameAgentTeardownRegion -StatePath $script:StatePath -Region 'eu-west-1' | Should -Be 'eu-west-1'
        $script:YqCalls | Should -HaveCount 1
        $script:YqCalls[0] | Should -Match ([regex]::Escape('.agents.gameagentruntime.bedrock_agentcore.agent_arn'))
    }

    It 'Stops when yq cannot read the state file' {
        Set-TestYq -ExitCode 1
        { Assert-GameAgentTeardownRegion -StatePath $script:StatePath -Region 'us-west-2' -ErrorAction SilentlyContinue } |
            Should -Throw '*Could not read*nothing was deleted*'
        Test-Path -LiteralPath $script:StatePath | Should -BeTrue
    }

    It 'Proceeds when the state records no runtime ARN' {
        Set-TestYq -Arn 'null'
        Assert-GameAgentTeardownRegion -StatePath $script:StatePath -Region 'us-west-2' | Should -BeNullOrEmpty
    }

    It 'Proceeds without reading anything when there is no state file' {
        Set-TestYq -Arn $script:RuntimeArn
        $missing = Join-Path $TestDrive 'no-deployment' '.bedrock_agentcore.yaml'
        Assert-GameAgentTeardownRegion -StatePath $missing -Region 'us-west-2' | Should -BeNullOrEmpty
        $script:YqCalls | Should -HaveCount 0
    }

    It 'Stops when yq is not installed and a state file exists' {
        $savedPath = $env:PATH
        try {
            $env:PATH = (New-Item -ItemType Directory -Path (Join-Path $TestDrive 'empty-bin') -Force).FullName
            { Assert-GameAgentTeardownRegion -StatePath $script:StatePath -Region 'us-west-2' } |
                Should -Throw '*yq not found*nothing was deleted*'
        } finally {
            $env:PATH = $savedPath
        }
    }
}
