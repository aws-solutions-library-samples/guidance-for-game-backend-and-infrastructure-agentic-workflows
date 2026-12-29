function Get-GameAgentFrontendImageTag {
    <#
    .SYNOPSIS
        Builds the unique per-deploy frontend image tag (same format as deploy.sh).
    .DESCRIPTION
        Returns `deploy-<short sha>-<yyyyMMddHHmmss>`. The short sha comes from
        `git rev-parse --short HEAD` in the repository root. When git is not
        installed, the checkout is not a repository, the repository has no
        commits, or git prints anything other than a hexadecimal sha, the sha
        part is the literal `manual`, as in deploy.sh.
    .PARAMETER RepoRoot
        The repository root passed to `git -C`.
    .PARAMETER GetShortSha
        Test seam: a scriptblock that takes the repository root and returns the
        short sha output. Defaults to running git.
    .PARAMETER Timestamp
        Test seam: the time used for the timestamp part. Defaults to now.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$RepoRoot,

        [scriptblock]$GetShortSha,

        [datetime]$Timestamp = (Get-Date)
    )

    if (-not $GetShortSha) {
        $GetShortSha = {
            param([string]$Root)
            if (-not (Get-Command git -CommandType Application -ErrorAction SilentlyContinue)) { return $null }
            $global:LASTEXITCODE = 0
            $output = git -C $Root rev-parse --short HEAD 2>$null
            if ($LASTEXITCODE -ne 0) { return $null }
            return $output
        }
    }

    $shortSha = $null
    try {
        $shortSha = ((& $GetShortSha $RepoRoot) | Out-String).Trim()
    } catch {
        $shortSha = $null
    }
    if (-not $shortSha -or $shortSha -notmatch '^[0-9a-f]{4,40}$') { $shortSha = 'manual' }

    return "deploy-$shortSha-$($Timestamp.ToString('yyyyMMddHHmmss'))"
}
