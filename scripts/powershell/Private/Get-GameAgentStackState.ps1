function Get-GameAgentStackState {
    <#
    .SYNOPSIS
        Looks up one CloudFormation stack and reports whether it is present,
        absent or unknown.
    .DESCRIPTION
        A stack counts as absent only on CloudFormation's explicit
        stack-does-not-exist ValidationError. Any other failure, such as
        AccessDenied, throttling or a network error, is not proof that the stack
        is gone. The teardown used to read every failed lookup as "not found",
        skip the stack and report success while it kept running (#874).

        Mirrors lookup_stack in scripts/teardown.sh and the lookups in
        scripts/infrastructure/teardown-kb.sh.
        Returns an object with State (present, absent or unknown) and Error, the
        first line of the CLI's message when the state is unknown.
    .PARAMETER StackName
        The stack to look up.
    .PARAMETER Region
        The Region to look it up in.
    .PARAMETER ProfileArgs
        The --profile arguments, if any, passed to the AWS CLI.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$StackName,

        [Parameter(Mandatory)]
        [string]$Region,

        [string[]]$ProfileArgs = @()
    )

    $output = (& aws cloudformation describe-stacks --stack-name $StackName --region $Region @ProfileArgs 2>&1 |
        Out-String)
    if ($LASTEXITCODE -eq 0) {
        return [pscustomobject]@{ State = 'present'; Error = '' }
    }
    if ($output -match 'ValidationError' -and $output -match 'does not exist') {
        return [pscustomobject]@{ State = 'absent'; Error = '' }
    }
    $firstLine = @($output -split '\r?\n' | Where-Object { $_.Trim() } | Select-Object -First 1)
    return [pscustomobject]@{ State = 'unknown'; Error = "$($firstLine -join '')".Trim() }
}
