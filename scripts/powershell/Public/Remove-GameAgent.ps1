function Remove-GameAgent {
    <#
    .SYNOPSIS
        Removes all Game Agent infrastructure from AWS.
    .DESCRIPTION
        Full teardown matching teardown.sh: security (with bucket cleanup),
        observability, KBs, prompts, frontend, guardrails, AgentCore Runtime + Memory,
        orphaned resources, base infrastructure, access logs bucket, KB docs.

        A resource counts as gone only on an explicit not-found answer or a
        confirmed deletion. A stack lookup, AgentCore deletion or orphan listing
        that fails for any other reason leaves that resource unconfirmed. The
        closing summary lists what was deleted, what was not found and what could
        not be confirmed, and an unconfirmed result ends in a terminating error
        instead of the success message (#874).
    .PARAMETER ProjectName
        Project name used during deployment. Default: "game-agent".
    .PARAMETER Region
        AWS region. Default: "us-west-2".
    .PARAMETER Profile
        AWS CLI profile. Default: reads from ui/.env.local or uses "default".
    .PARAMETER Force
        Skip confirmation prompt (equivalent to bash --yes flag).
    .EXAMPLE
        Remove-GameAgent -Force
    .EXAMPLE
        Remove-GameAgent -Profile demo
    #>
    [CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
    param(
        [string]$ProjectName = 'game-agent',
        [string]$Region = 'us-west-2',
        [string]$Profile,
        [switch]$Force
    )

    $ErrorActionPreference = 'Stop'
    $repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '../../..')).Path
    $backendPath = Join-Path $repoRoot 'backend'

    # Resolve profile
    $resolved = Resolve-GameAgentProfile -Profile $Profile
    $Profile = $resolved.Profile
    $profileArgs = $resolved.ProfileArgs

    # Stop before the first deletion when the deployment state records another
    # Region or cannot be read (#861). Steps 0-3.5 delete in -Region while Step 4
    # acts on the resources named in the state file, so a mismatch used to tear
    # down a mixture of two Regions.
    $agentcoreState = Join-Path $backendPath '.bedrock_agentcore.yaml'
    $null = Assert-GameAgentTeardownRegion -StatePath $agentcoreState -Region $Region
    $deploymentStateFound = Test-Path -LiteralPath $agentcoreState -PathType Leaf

    # What each step really found, so the closing summary cannot report a partial
    # teardown as a complete one (#854, #874). Unknown stacks are those whose
    # lookup itself failed; unknown AgentCore resources are those whose deletion
    # failed for a reason other than ResourceNotFound. Neither is known to be
    # gone, so either makes the run incomplete. Mirrors scripts/teardown.sh.
    $deletedStacks = [System.Collections.Generic.List[string]]::new()
    $missingStacks = [System.Collections.Generic.List[string]]::new()
    $unknownStacks = [System.Collections.Generic.List[string]]::new()
    $unknownAgentCore = [System.Collections.Generic.List[string]]::new()
    $uncheckedOrphans = [System.Collections.Generic.List[string]]::new()
    $agentcoreOutcome = 'none'
    $memoryOutcome = 'none'
    $agentcoreStateKept = $false
    $kbHelperError = ''
    $runtimeId = ''
    $memoryId = ''

    function Invoke-Aws {
        param([Parameter(ValueFromRemainingArguments)][string[]]$AwsArgs)
        $allArgs = $AwsArgs + $profileArgs
        $result = & aws @allArgs 2>&1
        if ($LASTEXITCODE -ne 0) { throw "aws $($allArgs -join ' ') failed: $result" }
        return $result
    }

    function Get-FirstLine {
        param($Output)
        $line = @(($Output | Out-String) -split '\r?\n' | Where-Object { $_.Trim() } | Select-Object -First 1)
        return "$($line -join '')".Trim()
    }

    # Returns $true only when the stack is present. An absent stack is recorded
    # as not found; a stack whose lookup failed is reported, left in place and
    # recorded as unchecked.
    function Test-Stack {
        param([string]$StackName)
        $lookup = Get-GameAgentStackState -StackName $StackName -Region $Region -ProfileArgs $profileArgs
        if ($lookup.State -eq 'present') { return $true }
        if ($lookup.State -eq 'absent') {
            Write-GameAgentStatus "Stack not found (already deleted): $StackName" -Type Info
            $missingStacks.Add($StackName)
            return $false
        }
        Write-GameAgentStatus "Could not determine whether $StackName exists - it was left in place" -Type Error
        if ($lookup.Error) { Write-Host "   $($lookup.Error)" }
        $unknownStacks.Add($StackName)
        return $false
    }

    # Deletes a stack Test-Stack found and waits for the deletion. A failed
    # deletion or wait throws, ending the teardown before the success message.
    function Remove-PresentStack {
        param([string]$StackName)
        Write-GameAgentStatus "Deleting stack: $StackName..." -Type Warning
        Invoke-Aws cloudformation delete-stack --stack-name $StackName --region $Region | Out-Null
        Write-GameAgentStatus "Waiting for stack deletion: $StackName..." -Type Info
        Invoke-Aws cloudformation wait stack-delete-complete --stack-name $StackName --region $Region | Out-Null
        Write-GameAgentStatus "Stack deleted: $StackName" -Type Success
        $deletedStacks.Add($StackName)
    }

    # Helper: delete a CFN stack with wait
    function Remove-Stack {
        param([string]$StackName)
        if (Test-Stack $StackName) { Remove-PresentStack $StackName }
    }

    # Runs one bedrock-agentcore-control deletion and returns deleted, gone or
    # unknown. Only an explicit ResourceNotFound answer means the resource is
    # already gone: an AccessDenied, throttled or conflicting deletion is not.
    # An unknown deletion is recorded and makes the run incomplete.
    function Remove-AgentCoreResource {
        param([string]$Label, [string[]]$OperationArgs)
        $output = & aws bedrock-agentcore-control @OperationArgs --region $Region @profileArgs 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-GameAgentStatus "$Label deleted" -Type Success
            return 'deleted'
        }
        if (($output | Out-String) -match 'ResourceNotFound') {
            Write-GameAgentStatus "$Label was already deleted" -Type Info
            return 'gone'
        }
        $unknownAgentCore.Add($Label)
        Write-GameAgentStatus "Could not delete $Label - it may still exist" -Type Error
        $firstLine = Get-FirstLine $output
        if ($firstLine) { Write-Host "   $firstLine" }
        return 'unknown'
    }

    # Looks up the runtime and returns present, gone or unknown. Only an explicit
    # ResourceNotFound answer confirms it is gone.
    function Get-RuntimeState {
        param([string]$Id)
        $output = & aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id $Id --region $Region @profileArgs 2>&1
        if ($LASTEXITCODE -eq 0) { return [pscustomobject]@{ State = 'present'; Error = '' } }
        if (($output | Out-String) -match 'ResourceNotFound') { return [pscustomobject]@{ State = 'gone'; Error = '' } }
        return [pscustomobject]@{ State = 'unknown'; Error = (Get-FirstLine $output) }
    }

    # Lists the AgentCore resources a JMESPath query selects. Listed is $false when
    # the listing itself failed: that is not proof nothing was left behind.
    function Get-AgentCoreIds {
        param([string]$Operation, [string]$Query)
        $output = @(& aws bedrock-agentcore-control $Operation --region $Region @profileArgs --query $Query --output text 2>&1)
        if ($LASTEXITCODE -ne 0) {
            return [pscustomobject]@{ Listed = $false; Ids = @(); Error = (Get-FirstLine $output) }
        }
        $stdout = $output | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] }
        $ids = @(($stdout | Out-String) -split '\s+' | Where-Object { $_ -and $_ -ne 'None' })
        return [pscustomobject]@{ Listed = $true; Ids = $ids; Error = '' }
    }

    Write-Host ''
    Write-Host ('=' * 60) -ForegroundColor Red
    Write-GameAgentStatus 'WARNING: This will delete ALL Game Agent resources!' -Type Warning
    Write-Host ('=' * 60) -ForegroundColor Red
    Write-Host ''

    if ($Force) { $ConfirmPreference = 'None' }
    if (-not $PSCmdlet.ShouldProcess('all GameAgent AWS resources', 'Remove')) {
        Write-GameAgentStatus 'Teardown cancelled' -Type Warning
        return
    }

    # Verify credentials
    $accountId = ((Invoke-Aws sts get-caller-identity --region $Region --query Account --output text) | Out-String).Trim()
    Write-GameAgentStatus "Tearing down from AWS Account: $accountId" -Type Info
    Write-Host "Region: $Region"
    Write-Host ''

    # ── Step 0: Security infrastructure + CloudTrail bucket ──
    Write-GameAgentStatus 'Step 0: Deleting security infrastructure (WAF + CloudTrail)...' -Type Info
    if (Test-Stack "$ProjectName-security") {
        # Stop CloudTrail logging
        try { Invoke-Aws cloudtrail stop-logging --name "$ProjectName-trail" --region $Region | Out-Null } catch {}

        # Empty CloudTrail logs bucket (versioned)
        $ctBucket = "$ProjectName-cloudtrail-logs-$accountId-$Region"
        $null = & aws s3api head-bucket --bucket $ctBucket @profileArgs 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-GameAgentStatus "Emptying CloudTrail logs bucket (versioned)..." -Type Info
            while ($true) {
                $versions = (Invoke-Aws s3api list-object-versions --bucket $ctBucket --max-keys 1000 --output json --region $Region) | ConvertFrom-Json
                $objects = @()
                if ($versions.Versions) { $objects += $versions.Versions | ForEach-Object { @{ Key = $_.Key; VersionId = $_.VersionId } } }
                if ($versions.DeleteMarkers) { $objects += $versions.DeleteMarkers | ForEach-Object { @{ Key = $_.Key; VersionId = $_.VersionId } } }
                if ($objects.Count -eq 0) { Write-Host '   Bucket emptied'; break }
                Write-Host "   Deleting $($objects.Count) object versions..."
                $deleteJson = @{ Objects = $objects } | ConvertTo-Json -Compress -Depth 5
                $tmpFile = [System.IO.Path]::GetTempFileName()
                Set-Content $tmpFile $deleteJson
                Invoke-Aws s3api delete-objects --bucket $ctBucket --delete "file://$tmpFile" --region $Region | Out-Null
                Remove-Item $tmpFile -ErrorAction SilentlyContinue
                if (-not $versions.IsTruncated) { break }
            }
        }
        Remove-PresentStack "$ProjectName-security"
    }
    Write-Host ''

    # ── Step 1: Observability ──
    Write-GameAgentStatus 'Step 1: Deleting observability stack...' -Type Info
    Remove-Stack "$ProjectName-observability"
    Write-Host ''

    # ── Step 1.5: Knowledge Bases ──
    # The helper adds each stack's outcome to $kbOutcomes as it goes, so the
    # closing summary still names the stacks it reached if it then fails. On a
    # failure, carry on with the rest of the teardown, as scripts/teardown.sh
    # does, and count the run as incomplete.
    Write-GameAgentStatus 'Step 1.5: Deleting Knowledge Bases...' -Type Info
    $kbOutcomes = [System.Collections.Generic.List[object]]::new()
    try {
        $null = Invoke-GameAgentKBTeardown -Region $Region -ProfileArgs $profileArgs -ProjectName $ProjectName `
            -Outcomes $kbOutcomes
    } catch {
        $kbHelperError = Get-FirstLine $_.Exception.Message
        if (-not $kbHelperError) { $kbHelperError = 'it failed without a message' }
        Write-GameAgentStatus "Knowledge Base teardown failed: $kbHelperError" -Type Error
    }
    foreach ($kbOutcome in $kbOutcomes) {
        switch ($kbOutcome.Outcome) {
            'deleted' { $deletedStacks.Add($kbOutcome.StackName) }
            'missing' { $missingStacks.Add($kbOutcome.StackName) }
            default { $unknownStacks.Add($kbOutcome.StackName) }
        }
    }
    Write-Host ''

    # ── Step 1.6: Managed Prompts ──
    Write-GameAgentStatus 'Step 1.6: Deleting Bedrock Managed Prompts...' -Type Info
    Invoke-GameAgentPromptTeardown -Region $Region -ProfileArgs $profileArgs
    Write-Host ''

    # ── Step 2: Frontend ──
    Write-GameAgentStatus 'Step 2: Deleting frontend...' -Type Info
    Remove-Stack "$ProjectName-frontend"
    # Frontend VPC, created only in accounts without a default VPC
    Remove-Stack "$ProjectName-frontend-network"
    Write-Host ''

    # ── Step 3.5: Guardrails ──
    Write-GameAgentStatus 'Step 3.5: Deleting Bedrock Guardrails...' -Type Info
    Remove-Stack "$ProjectName-guardrails"
    Write-Host ''

    # ── Step 4: AgentCore Runtime + Memory ──
    Write-GameAgentStatus 'Step 4: Deleting AgentCore Runtime and Memory...' -Type Info
    if ($Profile) { $env:AWS_PROFILE = $Profile }
    $env:AWS_REGION = $Region
    Push-Location $backendPath
    try {
        if ($deploymentStateFound) {
            $runtimeArn = ((yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_arn' $agentcoreState 2>$null) | Out-String).Trim()
            $runtimeId = if ($runtimeArn -and $runtimeArn -ne 'null') { $runtimeArn.Split('/')[-1] } else { '' }
            $memoryId = ((yq eval '.agents.gameagentruntime.memory.memory_id' $agentcoreState 2>$null) | Out-String).Trim()
            if ($memoryId -eq 'null') { $memoryId = '' }

            # Delete Memory first
            if ($memoryId) {
                Write-GameAgentStatus "Deleting AgentCore Memory: $memoryId" -Type Info
                $memoryOutcome = Remove-AgentCoreResource "AgentCore Memory $memoryId" @('delete-memory', '--memory-id', $memoryId)
            } else {
                Write-GameAgentStatus 'No memory ID found in configuration' -Type Warning
            }

            # Delete Runtime. agentcore destroy reports failure through its exit
            # status, which a try/catch never sees; check it, then verify the
            # runtime directly.
            Write-GameAgentStatus "Deleting AgentCore Runtime: $runtimeId" -Type Info
            $destroyFailed = $false
            try {
                & uv run agentcore destroy --force --delete-ecr-repo | Out-Host
                if ($LASTEXITCODE -ne 0) { $destroyFailed = $true }
            } catch {
                $destroyFailed = $true
            }
            if ($destroyFailed) {
                Write-GameAgentStatus 'agentcore destroy failed - verifying the runtime directly' -Type Warning
            }

            # Wait for runtime deletion. Only an explicit ResourceNotFound answer
            # confirms it: an AccessDenied lookup used to read as "deleted", and
            # the state file was then removed, leaving nothing to retry with.
            if ($runtimeId) {
                Write-GameAgentStatus 'Waiting for AgentCore Runtime deletion...' -Type Info
                $maxWait = 300; $elapsed = 0
                $lookup = Get-RuntimeState $runtimeId
                while ($lookup.State -eq 'present' -and $elapsed -lt $maxWait) {
                    Write-Host "   Still deleting... (${elapsed}s elapsed)"
                    Start-Sleep -Seconds 10; $elapsed += 10
                    $lookup = Get-RuntimeState $runtimeId
                }
                if ($lookup.State -eq 'gone') {
                    Write-GameAgentStatus 'AgentCore Runtime deleted' -Type Success
                } elseif ($lookup.State -eq 'present') {
                    $agentcoreOutcome = 'unknown'
                    Write-GameAgentStatus "Runtime deletion timeout after ${maxWait}s" -Type Warning
                    Write-Host "   The runtime still answers in $Region, so it was not deleted"
                } elseif ($destroyFailed) {
                    # Both the deletion and its verification failed, so nothing
                    # here says the runtime is gone.
                    $agentcoreOutcome = 'unknown'
                    Write-GameAgentStatus "Could not verify that AgentCore Runtime $runtimeId was deleted" -Type Error
                    if ($lookup.Error) { Write-Host "   $($lookup.Error)" }
                } else {
                    Write-GameAgentStatus 'AgentCore Runtime deleted' -Type Success
                }
            }

            # The state file names the runtime and the Memory a retry needs, so
            # keep it whenever either deletion was not confirmed (#854, #868).
            if ($agentcoreOutcome -eq 'unknown' -or $unknownAgentCore.Count -gt 0) {
                $agentcoreStateKept = $true
                Write-GameAgentStatus 'Keeping .bedrock_agentcore.yaml so the teardown can be retried' -Type Info
            } else {
                Remove-Item -LiteralPath $agentcoreState -ErrorAction SilentlyContinue
            }
        } else {
            Write-GameAgentStatus 'No runtime configuration found' -Type Warning
        }

        # ── Step 4b: Orphaned resources ──
        # A runtime or Memory already DELETING is skipped: its deletion was
        # already requested (Step 4's Memory usually is), and a second request
        # can be refused with a ConflictException that is not a failure.
        Write-GameAgentStatus 'Checking for orphaned AgentCore resources...' -Type Info
        $orphanRuntimes = Get-AgentCoreIds 'list-agent-runtimes' `
            'agentRuntimes[?starts_with(agentRuntimeName, `gameagent`) && status != `DELETING`].agentRuntimeId'
        if ($orphanRuntimes.Listed) {
            foreach ($rid in $orphanRuntimes.Ids) {
                # Step 4 already reported this runtime's unconfirmed deletion.
                if ($rid -eq $runtimeId -and $agentcoreOutcome -eq 'unknown') { continue }
                Write-GameAgentStatus "Deleting orphaned runtime: $rid" -Type Info
                $null = Remove-AgentCoreResource "orphaned AgentCore Runtime $rid" @('delete-agent-runtime', '--agent-runtime-id', $rid)
            }
        } else {
            $uncheckedOrphans.Add('runtimes')
            Write-GameAgentStatus 'Could not list AgentCore runtimes, so orphaned runtimes were not checked' -Type Error
            if ($orphanRuntimes.Error) { Write-Host "   $($orphanRuntimes.Error)" }
        }

        $orphanMemories = Get-AgentCoreIds 'list-memories' `
            'memories[?starts_with(id, `gameagent`) && status != `DELETING`].id'
        if ($orphanMemories.Listed) {
            if ($orphanMemories.Ids.Count -gt 0) {
                foreach ($mid in $orphanMemories.Ids) {
                    # Step 4 already reported this Memory's failed deletion.
                    if ($mid -eq $memoryId -and $memoryOutcome -eq 'unknown') { continue }
                    Write-GameAgentStatus "Deleting orphaned memory: $mid" -Type Info
                    $null = Remove-AgentCoreResource "orphaned AgentCore Memory $mid" @('delete-memory', '--memory-id', $mid)
                }
            } else {
                Write-GameAgentStatus 'No orphaned memories found' -Type Success
            }
        } else {
            $uncheckedOrphans.Add('memories')
            Write-GameAgentStatus 'Could not list AgentCore memories, so orphaned memories were not checked' -Type Error
            if ($orphanMemories.Error) { Write-Host "   $($orphanMemories.Error)" }
        }
    } finally { Pop-Location }
    Write-Host ''

    # ── Step 5: Base infrastructure + access logs bucket ──
    Write-GameAgentStatus 'Step 5: Deleting base infrastructure...' -Type Info

    # Delete access logs bucket (has DeletionPolicy: Retain)
    $accessLogsBucket = "$ProjectName-access-logs-$accountId-$Region"
    $null = & aws s3api head-bucket --bucket $accessLogsBucket @profileArgs 2>&1
    if ($LASTEXITCODE -eq 0) {
        Write-GameAgentStatus "Deleting access logs bucket: $accessLogsBucket" -Type Info
        try { Invoke-Aws s3 rb "s3://$accessLogsBucket" --force --region $Region | Out-Null }
        catch { Write-GameAgentStatus 'Could not delete access logs bucket' -Type Warning }
    }

    # Empty the frontend CodeBuild source bucket so CloudFormation can delete it
    $frontendBuildBucket = "$ProjectName-frontend-build-$accountId-$Region"
    & aws s3api head-bucket --bucket $frontendBuildBucket @profileArgs 2>&1 | Out-Null
    if ($LASTEXITCODE -eq 0) {
        Write-GameAgentStatus "Emptying frontend build source bucket: $frontendBuildBucket" -Type Info
        try { Invoke-Aws s3 rm "s3://$frontendBuildBucket" --recursive --region $Region | Out-Null }
        catch { Write-GameAgentStatus 'Could not empty the frontend build source bucket' -Type Warning }
    }

    Remove-Stack "$ProjectName-infrastructure"
    Write-Host ''

    # ── Step 5c: Solution ID tracking stack ──
    # Mirrors Step 5c in scripts/teardown.sh.
    Write-GameAgentStatus 'Step 5c: Deleting Solution ID tracking stack...' -Type Info
    Remove-Stack "$ProjectName-solution-tracking"
    Write-Host ''

    # ── Step 6: KB docs cleanup ──
    Write-GameAgentStatus 'Step 6: Cleaning up downloaded documentation...' -Type Info
    $kbSourcesDir = Join-Path $repoRoot 'docs/kb-sources'
    if (Test-Path $kbSourcesDir) {
        Get-ChildItem -Path $kbSourcesDir -Recurse -Filter '*.md' | Remove-Item -Force -ErrorAction SilentlyContinue
        Write-GameAgentStatus 'Removed downloaded markdown files' -Type Success
    }
    $kbCache = Join-Path $repoRoot 'docs/.kb-cache'
    if (Test-Path $kbCache) {
        Remove-Item $kbCache -Recurse -Force -ErrorAction SilentlyContinue
        Write-GameAgentStatus 'Removed scraper cache' -Type Success
    }

    # ── Summary ──
    # A resource whose state could not be established may still be running and
    # billing, so the run is incomplete however much else succeeded.
    $teardownIncomplete = $unknownStacks.Count -gt 0 -or $agentcoreOutcome -eq 'unknown' -or
        $unknownAgentCore.Count -gt 0 -or $uncheckedOrphans.Count -gt 0 -or [bool]$kbHelperError

    Write-Host ''
    if ($teardownIncomplete) {
        Write-Host ('=' * 60) -ForegroundColor Red
        Write-GameAgentStatus 'Game Agent teardown is incomplete!' -Type Warning
        Write-Host ('=' * 60) -ForegroundColor Red
        if ($deletedStacks.Count -gt 0) { Write-Host "   Stacks deleted: $($deletedStacks -join ' ')" }
        if ($unknownStacks.Count -gt 0) {
            Write-Host "   Stacks that could not be checked: $($unknownStacks -join ' ')"
            Write-Host '   Those lookups failed, so the stacks are not known to be gone.'
        }
        if ($agentcoreOutcome -eq 'unknown') { Write-Host '   AgentCore Runtime: the deletion could not be confirmed.' }
        if ($unknownAgentCore.Count -gt 0) {
            Write-Host '   AgentCore resources that could not be deleted:'
            foreach ($resource in $unknownAgentCore) { Write-Host "     - $resource" }
        }
        if ($kbHelperError) { Write-Host "   Knowledge Base teardown: $kbHelperError" }
        foreach ($kind in $uncheckedOrphans) {
            Write-Host "   Orphaned AgentCore $kind could not be listed, so they were not checked."
        }
        if ($agentcoreStateKept) {
            Write-Host '   backend/.bedrock_agentcore.yaml was kept so the teardown can be retried.'
        }
        if ($missingStacks.Count -gt 0) { Write-Host "   Stacks not found: $($missingStacks -join ' ')" }
        Write-Host ''
        Write-Host '   Fix the cause, re-run the teardown, then check the account.'
    } elseif ($deletedStacks.Count -gt 0) {
        Write-Host ('=' * 60) -ForegroundColor Green
        Write-GameAgentStatus 'Teardown completed successfully!' -Type Success
        Write-Host ('=' * 60) -ForegroundColor Green
        Write-Host "   Stacks deleted: $($deletedStacks -join ' ')"
        if ($missingStacks.Count -gt 0) { Write-Host "   Stacks not found: $($missingStacks -join ' ')" }
    } elseif ($deploymentStateFound) {
        # A deployment state existed, so Step 4 tore down the AgentCore
        # resources it recorded, yet not one stack matched. That is a partial
        # teardown and must not read as a complete one (#854).
        $teardownIncomplete = $true
        Write-Host ('=' * 60) -ForegroundColor Red
        Write-GameAgentStatus 'Game Agent teardown is incomplete!' -Type Warning
        Write-Host ('=' * 60) -ForegroundColor Red
        Write-Host "   No Game Agent stack was found in $Region."
        Write-Host "   Stacks not found: $($missingStacks -join ' ')"
        Write-Host '   A deployment state file was present, so the AgentCore resources it'
        Write-Host '   recorded were torn down.'
        Write-Host ''
        Write-Host '   If the stacks were deployed to another Region, tear that Region down too:'
        Write-Host '     Remove-GameAgent -Region <deployment region>'
    } else {
        Write-GameAgentStatus "Nothing to tear down: no Game Agent stack was found in $Region" -Type Info
        Write-Host '   and there was no deployment state file.'
    }
    Write-Host ''
    Write-Host 'Account-wide resources preserved:' -ForegroundColor Cyan
    Write-Host '  - /aws/spans (CloudWatch Transaction Search log group)'
    Write-Host '  - CloudWatch Transaction Search configuration'
    Write-Host '  - X-Ray resource policies'
    Write-Host ''

    if ($teardownIncomplete) {
        throw 'Teardown incomplete - review the summary above'
    }
}
