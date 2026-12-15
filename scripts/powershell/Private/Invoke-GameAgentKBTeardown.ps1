function Invoke-GameAgentKBTeardown {
    <# Tears down all 3 Knowledge Base stacks: empties buckets, deletes stacks, cleans .env.local. #>
    [CmdletBinding()]
    param([string]$Region, [string[]]$ProfileArgs, [string]$ProjectName = 'game-agent')

    $repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '../../..')).Path
    $envFile = Join-Path $repoRoot 'backend/.env.local'

    # Knowledge Bases this run saw gone: deleted, or already missing. Only their
    # IDs leave backend/.env.local, so a stack whose deletion was not confirmed
    # keeps the ID a retry or a local check still needs (#872, #874).
    $confirmedGone = [System.Collections.Generic.List[string]]::new()
    $unconfirmed = [System.Collections.Generic.List[string]]::new()

    function Remove-KBStack {
        param([string]$KBName)
        $stackName = "$ProjectName-kb-$KBName"

        & aws cloudformation describe-stacks --stack-name $stackName --region $Region @ProfileArgs 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            # shortcut: as before this change, any failed lookup counts as a
            # missing stack. Telling a denied or throttled lookup apart from a
            # stack that is gone is #869's fix, still open for this path.
            Write-GameAgentStatus "Stack $stackName does not exist, skipping" -Type Warning
            $confirmedGone.Add($KBName)
            return
        }

        # Empty document bucket
        $bucket = (& aws cloudformation describe-stacks --stack-name $stackName --region $Region @ProfileArgs `
            --query 'Stacks[0].Outputs[?OutputKey==`DocumentBucketName`].OutputValue' --output text 2>$null) | Out-String
        $bucket = $bucket.Trim()
        if ($bucket) {
            & aws s3api head-bucket --bucket $bucket --region $Region @ProfileArgs 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) {
                Write-GameAgentStatus "Emptying $KBName document bucket..." -Type Info
                & aws s3 rm "s3://$bucket" --recursive --region $Region @ProfileArgs 2>$null | Out-Null
            }
        }

        Write-GameAgentStatus "Deleting $KBName KB stack..." -Type Info
        & aws cloudformation delete-stack --stack-name $stackName --region $Region @ProfileArgs
        & aws cloudformation wait stack-delete-complete --stack-name $stackName --region $Region @ProfileArgs
        if ($LASTEXITCODE -ne 0) {
            # The wait did not answer that the stack is gone, so this run cannot
            # report it torn down and keeps its Knowledge Base ID.
            Write-GameAgentStatus "Could not confirm that $stackName was deleted - its Knowledge Base ID was kept" -Type Warning
            $unconfirmed.Add($stackName)
            return
        }

        Write-GameAgentStatus "$KBName KB torn down" -Type Success
        $confirmedGone.Add($KBName)
    }

    foreach ($kb in @('gamelift', 'eks', 'cost')) { Remove-KBStack $kb }

    # Clean .env.local. Invoke-GameAgentKBDeploy writes the GBAW_-prefixed names
    # and removes both spellings before writing, so both go here too: the backend
    # reads the prefixed ones, and leaving them behind pointed it at deleted
    # Knowledge Bases (#876).
    if ($confirmedGone.Count -gt 0 -and (Test-Path $envFile)) {
        $names = @($confirmedGone | ForEach-Object { $_.ToUpperInvariant() })
        $patterns = @("^(GBAW_)?($($names -join '|'))_KB_ID=")
        # The legacy single-KB name belongs to no one stack, so it goes only once
        # every stack is confirmed gone. It is KNOWLEDGE_BASE_ID, not
        # KNOWLEDGE_BASE_KB_ID: the KNOWLEDGE_BASE alternative this pattern used
        # to carry matched no name either script writes.
        if ($unconfirmed.Count -eq 0) { $patterns += '^(GBAW_)?KNOWLEDGE_BASE_ID=' }
        $pattern = $patterns -join '|'

        $content = @(Get-Content $envFile)
        $kept = @($content | Where-Object { $_ -notmatch $pattern })
        if ($kept.Count -lt $content.Count) {
            # -Value rejects an empty array, so write text: a file whose every
            # line was a Knowledge Base ID is left empty, not unwritten.
            Set-Content -LiteralPath $envFile -Value ($kept -join [Environment]::NewLine)
        }
    }

    if ($unconfirmed.Count -gt 0) {
        Write-GameAgentStatus "Knowledge Base teardown is incomplete - stacks not confirmed deleted: $($unconfirmed -join ', ')" -Type Warning
        return
    }
    Write-GameAgentStatus 'All Knowledge Bases torn down' -Type Success
}
