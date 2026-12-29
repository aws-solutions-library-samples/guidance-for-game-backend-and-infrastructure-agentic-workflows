BeforeAll {
    . (Join-Path $PSScriptRoot '..' 'Private' 'Get-GameAgentFrontendImageTag.ps1' | Resolve-Path)
    $script:fixedTime = [datetime]::new(2026, 1, 2, 3, 4, 5)
}

Describe 'Get-GameAgentFrontendImageTag' {
    It 'Uses the git short sha and a yyyyMMddHHmmss timestamp' {
        $tag = Get-GameAgentFrontendImageTag -RepoRoot 'repo' -Timestamp $script:fixedTime -GetShortSha { param($Root) 'abc1234' }
        $tag | Should -BeExactly 'deploy-abc1234-20260102030405'
    }

    It 'Passes the repository root to the sha lookup' {
        $script:seenRoot = $null
        Get-GameAgentFrontendImageTag -RepoRoot 'some/root' -Timestamp $script:fixedTime -GetShortSha {
            param($Root)
            $script:seenRoot = $Root
            'abc1234'
        } | Out-Null
        $script:seenRoot | Should -BeExactly 'some/root'
    }

    It 'Falls back to manual when the lookup returns nothing (git missing or failing)' {
        $tag = Get-GameAgentFrontendImageTag -RepoRoot 'repo' -Timestamp $script:fixedTime -GetShortSha { param($Root) $null }
        $tag | Should -BeExactly 'deploy-manual-20260102030405'
    }

    It 'Falls back to manual when the lookup throws' {
        $tag = Get-GameAgentFrontendImageTag -RepoRoot 'repo' -Timestamp $script:fixedTime -GetShortSha { param($Root) throw 'git not found' }
        $tag | Should -BeExactly 'deploy-manual-20260102030405'
    }

    It 'Falls back to manual when git prints a non-sha such as HEAD in an empty repository' {
        $tag = Get-GameAgentFrontendImageTag -RepoRoot 'repo' -Timestamp $script:fixedTime -GetShortSha { param($Root) 'HEAD' }
        $tag | Should -BeExactly 'deploy-manual-20260102030405'
    }

    It 'Falls back to manual for a directory that is not a git repository (default lookup)' {
        $dir = Join-Path ([System.IO.Path]::GetTempPath()) ("gbaw-notrepo-" + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $dir | Out-Null
        try {
            $env:GIT_CEILING_DIRECTORIES = Split-Path $dir -Parent
            $tag = Get-GameAgentFrontendImageTag -RepoRoot $dir -Timestamp $script:fixedTime
            $tag | Should -BeExactly 'deploy-manual-20260102030405'
        } finally {
            Remove-Item Env:GIT_CEILING_DIRECTORIES -ErrorAction SilentlyContinue
            Remove-Item -Path $dir -Recurse -Force
        }
    }

    It 'Produces a tag that is valid for a container image reference' {
        $tag = Get-GameAgentFrontendImageTag -RepoRoot 'repo' -GetShortSha { param($Root) 'abc1234' }
        $tag | Should -Match '^deploy-(?:[0-9a-f]{4,40}|manual)-\d{14}$'
        $tag.Length | Should -BeLessOrEqual 128
    }
}
