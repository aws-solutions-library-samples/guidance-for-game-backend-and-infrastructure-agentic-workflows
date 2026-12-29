BeforeAll {
    . (Join-Path $PSScriptRoot '..' 'Private' 'Set-GameAgentAlbIdleTimeout.ps1' | Resolve-Path)
    . (Join-Path $PSScriptRoot '..' 'Private' 'New-GameAgentAwsInvoker.ps1' | Resolve-Path)
    $script:albArn = 'arn:aws:elasticloadbalancing:us-west-2:123456789012:loadbalancer/app/example/0123456789abcdef'
}

Describe 'Set-GameAgentAlbIdleTimeout' {
    AfterEach {
        Remove-Item -Path function:aws -ErrorAction SilentlyContinue
        $global:LASTEXITCODE = 0
    }

    It 'Passes the attribute to the AWS CLI as one comma-joined argument' {
        $script:received = $null
        function global:aws {
            $script:received = $args
            $global:LASTEXITCODE = 0
            return '190'
        }
        $invoker = New-GameAgentAwsInvoker -ProfileArgs @('--profile', 'demo')
        $applied = Set-GameAgentAlbIdleTimeout -LoadBalancerArn $script:albArn -Region 'us-west-2' -InvokeAws $invoker

        $applied | Should -BeExactly '190'
        $argv = @($script:received)
        $argv[0] | Should -BeExactly 'elbv2'
        $argv[1] | Should -BeExactly 'modify-load-balancer-attributes'
        $index = [array]::IndexOf($argv, '--attributes')
        $index | Should -BeGreaterThan -1
        $argv[$index + 1] | Should -BeExactly 'Key=idle_timeout.timeout_seconds,Value=190'
        $argv[[array]::IndexOf($argv, '--load-balancer-arn') + 1] | Should -BeExactly $script:albArn
        $argv[[array]::IndexOf($argv, '--region') + 1] | Should -BeExactly 'us-west-2'
        $argv[[array]::IndexOf($argv, '--query') + 1] | Should -BeExactly 'Attributes[?Key==`idle_timeout.timeout_seconds`].Value'
        $argv | Should -Contain '--profile'
    }

    It 'Throws when the AWS CLI fails so the deploy stops' {
        function global:aws {
            $global:LASTEXITCODE = 254
        }
        $invoker = New-GameAgentAwsInvoker -ProfileArgs @() -Label 'AWS ELB command'
        { Set-GameAgentAlbIdleTimeout -LoadBalancerArn $script:albArn -Region 'us-west-2' -InvokeAws $invoker } |
            Should -Throw '*AWS ELB command failed*'
    }

    It 'Skips an empty or None load balancer ARN without calling AWS' {
        $script:calls = 0
        $invoker = { param([string[]]$AwsArgs) $script:calls++ }
        Set-GameAgentAlbIdleTimeout -LoadBalancerArn '' -Region 'us-west-2' -InvokeAws $invoker | Should -BeNullOrEmpty
        Set-GameAgentAlbIdleTimeout -LoadBalancerArn 'None' -Region 'us-west-2' -InvokeAws $invoker | Should -BeNullOrEmpty
        $script:calls | Should -Be 0
    }
}
