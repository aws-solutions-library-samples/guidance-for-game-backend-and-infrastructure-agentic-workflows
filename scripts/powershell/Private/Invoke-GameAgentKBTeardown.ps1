function Invoke-GameAgentKBTeardown {
    <#
    .SYNOPSIS
        Tears down the three Knowledge Base stacks and reports each stack's
        outcome.
    .DESCRIPTION
        Empties each document bucket, deletes the stack and waits for the
        deletion. A stack counts as missing only on CloudFormation's explicit
        does-not-exist answer, both before the deletion and when a failed wait
        is re-checked. Any other failure leaves the stack unknown. This used to
        read every failed lookup as "does not exist" and never checked the wait,
        so it reported Knowledge Bases torn down that were still running (#874).
        Mirrors scripts/infrastructure/teardown-kb.sh.

        Knowledge Base IDs are removed from backend/.env.local, in both the
        GBAW_ form the deployment writes and the older unprefixed form, but only
        for stacks confirmed deleted or missing. An incomplete teardown therefore
        keeps the IDs a retry or a local check still needs (#876).

        Returns one object per stack, with KB, StackName and Outcome (deleted,
        missing or unknown), for Remove-GameAgent's closing summary. Each object
        is also added to -Outcomes as soon as that stack is done, so a caller
        still has the stacks reached before an unexpected error.
    .PARAMETER Region
        The Region the stacks are in.
    .PARAMETER ProfileArgs
        The --profile arguments, if any, passed to the AWS CLI.
    .PARAMETER ProjectName
        Project name used during deployment. Default: "game-agent".
    .PARAMETER EnvFile
        The environment file to remove Knowledge Base IDs from. Default:
        backend/.env.local in this repository.
    .PARAMETER Outcomes
        A list to add each stack's outcome to as it is reached.
    #>
    [CmdletBinding()]
    param(
        [string]$Region,
        [string[]]$ProfileArgs = @(),
        [string]$ProjectName = 'game-agent',
        [string]$EnvFile,
        [System.Collections.Generic.List[object]]$Outcomes
    )

    if (-not $EnvFile) {
        $repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '../../..')).Path
        $EnvFile = Join-Path $repoRoot 'backend/.env.local'
    }

    function Remove-KBStack {
        param([string]$KBName)
        $stackName = "$ProjectName-kb-$KBName"

        $lookup = Get-GameAgentStackState -StackName $stackName -Region $Region -ProfileArgs $ProfileArgs
        if ($lookup.State -eq 'absent') {
            Write-GameAgentStatus "Stack $stackName does not exist, skipping" -Type Warning
            return 'missing'
        }
        if ($lookup.State -eq 'unknown') {
            Write-GameAgentStatus "Could not determine whether $stackName exists - it was left in place" -Type Error
            if ($lookup.Error) { Write-Host "   $($lookup.Error)" }
            return 'unknown'
        }

        # Empty the document bucket: CloudFormation cannot delete a non-empty one.
        $bucketOutput = & aws cloudformation describe-stacks --stack-name $stackName --region $Region @ProfileArgs `
            --query 'Stacks[0].Outputs[?OutputKey==`DocumentBucketName`].OutputValue' --output text 2>$null
        $bucket = if ($LASTEXITCODE -eq 0) { ($bucketOutput | Out-String).Trim() } else { '' }
        if ($bucket -and $bucket -ne 'None') {
            $null = & aws s3api head-bucket --bucket $bucket --region $Region @ProfileArgs 2>&1
            if ($LASTEXITCODE -eq 0) {
                Write-GameAgentStatus "Emptying $KBName document bucket..." -Type Info
                $null = & aws s3 rm "s3://$bucket" --recursive --region $Region @ProfileArgs 2>&1
            }
        }

        Write-GameAgentStatus "Deleting $KBName KB stack..." -Type Info
        $null = & aws cloudformation delete-stack --stack-name $stackName --region $Region @ProfileArgs 2>&1
        Write-GameAgentStatus "Waiting for $KBName KB deletion..." -Type Info
        $null = & aws cloudformation wait stack-delete-complete --stack-name $stackName --region $Region @ProfileArgs 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-GameAgentStatus "$KBName KB torn down" -Type Success
            return 'deleted'
        }

        # The wait failed. As with the first lookup, only CloudFormation's
        # explicit does-not-exist answer proves the stack is gone.
        $recheck = Get-GameAgentStackState -StackName $stackName -Region $Region -ProfileArgs $ProfileArgs
        if ($recheck.State -eq 'absent') {
            Write-GameAgentStatus "$KBName KB torn down (verified)" -Type Success
            return 'deleted'
        }
        if ($recheck.State -eq 'present') {
            Write-GameAgentStatus "$KBName KB stack deletion failed - stack still exists!" -Type Error
            return 'unknown'
        }
        Write-GameAgentStatus "Could not verify that $stackName was deleted - it was not recorded as deleted" -Type Error
        if ($recheck.Error) { Write-Host "   $($recheck.Error)" }
        return 'unknown'
    }

    if ($null -eq $Outcomes) { $Outcomes = [System.Collections.Generic.List[object]]::new() }
    $outcomes = @(foreach ($kb in @('gamelift', 'eks', 'cost')) {
        $outcome = [pscustomobject]@{ KB = $kb; StackName = "$ProjectName-kb-$kb"; Outcome = (Remove-KBStack $kb) }
        $Outcomes.Add($outcome)
        $outcome
    })
    $unconfirmed = @($outcomes | Where-Object { $_.Outcome -eq 'unknown' })

    if (Test-Path -LiteralPath $EnvFile) {
        $patterns = @($outcomes | Where-Object { $_.Outcome -ne 'unknown' } |
            ForEach-Object { "^(GBAW_)?$($_.KB.ToUpperInvariant())_KB_ID=" })
        # The older single-Knowledge-Base ID goes only once every stack is gone.
        if ($unconfirmed.Count -eq 0) { $patterns += '^(GBAW_)?KNOWLEDGE_BASE_ID=' }

        $lines = @(Get-Content -LiteralPath $EnvFile)
        $kept = @($lines | Where-Object {
            $line = $_
            -not ($patterns | Where-Object { $line -cmatch $_ })
        })
        if ($kept.Count -ne $lines.Count) {
            Set-Content -LiteralPath $EnvFile -Value $kept
            Write-GameAgentStatus "Removed Knowledge Base IDs from $EnvFile" -Type Success
        }
        if ($unconfirmed.Count -gt 0) {
            Write-GameAgentStatus 'Kept the Knowledge Base IDs of the stacks not confirmed deleted' -Type Info
        }
    }

    if ($unconfirmed.Count -gt 0) {
        Write-GameAgentStatus 'Knowledge Base teardown is incomplete!' -Type Warning
        Write-Host "   Stacks not confirmed deleted: $(($unconfirmed | ForEach-Object StackName) -join ' ')"
    } else {
        Write-GameAgentStatus 'All Knowledge Bases torn down' -Type Success
    }
    return $outcomes
}
