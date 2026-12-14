function Assert-GameAgentTeardownRegion {
    <#
    .SYNOPSIS
        Stop a teardown before its first deletion when the deployment state
        records another Region, or cannot be read.
    .DESCRIPTION
        backend/.bedrock_agentcore.yaml records the runtime ARN, and so the
        Region, of the deployment's AgentCore resources. Remove-GameAgent deletes
        stacks in -Region from Step 0 onward, but used to read the state file
        only at Step 4. A -Region that disagreed with the state therefore deleted
        whatever Game Agent stacks existed there, then acted on the AgentCore
        resources named in the state file, leaving the recorded deployment's
        stacks running (#861, the PowerShell counterpart of #854).

        Remove-GameAgent calls this before anything is deleted. It mirrors the
        preflight in scripts/teardown.sh:
          - no state file: nothing to compare, so the teardown proceeds;
          - a state file yq cannot read: throw, since the teardown cannot safely
            start without the Region and resources it records;
          - a runtime ARN in another Region: throw, naming both Regions and the
            command to re-run;
          - no runtime ARN, or a matching Region: proceed.
        Returns the Region the state records, or $null when it records none.
    .PARAMETER StatePath
        Path to backend/.bedrock_agentcore.yaml.
    .PARAMETER Region
        The Region this teardown is about to delete resources in.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$StatePath,
        [Parameter(Mandatory)][string]$Region
    )

    if (-not (Test-Path -LiteralPath $StatePath -PathType Leaf)) {
        return $null
    }

    if (-not (Get-Command yq -ErrorAction SilentlyContinue)) {
        throw ("yq not found, and it is required to read $StatePath - nothing was deleted. " +
            'Install: https://github.com/mikefarah/yq#install')
    }

    # Check yq's exit status rather than reading its output alone: an unreadable
    # file must stop the teardown here, not surface as an empty Region that lets
    # the deletions begin. yq's own message stays on the error stream.
    $global:LASTEXITCODE = 0
    $stateArn = ((& yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_arn' $StatePath) | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw ("Could not read $StatePath - nothing was deleted. The file records the Region and the " +
            'AgentCore resources of the deployment, so a teardown cannot safely start without it. ' +
            'Fix or remove the file, then re-run.')
    }

    $stateRegion = $null
    if ($stateArn -like 'arn:*') {
        $fields = $stateArn.Split(':')
        if ($fields.Count -gt 3 -and $fields[3]) { $stateRegion = $fields[3] }
    }

    if ($stateRegion -and $stateRegion -ne $Region) {
        throw ("Region mismatch - nothing was deleted. $StatePath records a deployment in $stateRegion, " +
            "but this teardown targets $Region. Tearing down $Region would delete the AgentCore " +
            "resources named in the state file and leave the $stateRegion stacks deployed. " +
            "Re-run against the deployed Region: Remove-GameAgent -Region $stateRegion")
    }

    return $stateRegion
}
