function Set-GameAgentAlbIdleTimeout {
    <#
    .SYNOPSIS
        Raises the frontend ALB idle timeout above the agent wall-clock budget.
    .DESCRIPTION
        Sets `idle_timeout.timeout_seconds` on the ECS Express load balancer, as
        deploy.sh does. At the 60s default the ALB severs long multi-specialist
        runs and the user sees neither an answer nor an error (#250). The call is
        idempotent. An empty or `None` load balancer ARN is skipped.

        The attribute is passed as one array element. Written unquoted on a
        PowerShell command line, `Key=...,Value=190` is an array that a
        `[string[]]` parameter joins with a space, and the AWS CLI then receives
        an attribute with no Value.
    .PARAMETER LoadBalancerArn
        The frontend load balancer ARN from the frontend stack outputs.
    .PARAMETER Region
        The deployment Region.
    .PARAMETER InvokeAws
        A scriptblock from New-GameAgentAwsInvoker that takes the AWS CLI
        arguments as one string array and throws on failure.
    .PARAMETER TimeoutSeconds
        The idle timeout to apply. Defaults to 190, the deploy.sh value.
    .OUTPUTS
        The applied timeout reported by the CLI, or $null when skipped.
    #>
    [CmdletBinding()]
    param(
        [AllowEmptyString()]
        [string]$LoadBalancerArn,

        [Parameter(Mandatory)]
        [string]$Region,

        [Parameter(Mandatory)]
        [scriptblock]$InvokeAws,

        [ValidateRange(1, 4000)]
        [int]$TimeoutSeconds = 190
    )

    if (-not $LoadBalancerArn -or $LoadBalancerArn -eq 'None') { return $null }

    $result = & $InvokeAws @(
        'elbv2', 'modify-load-balancer-attributes',
        '--load-balancer-arn', $LoadBalancerArn,
        '--attributes', "Key=idle_timeout.timeout_seconds,Value=$TimeoutSeconds",
        '--region', $Region,
        '--query', 'Attributes[?Key==`idle_timeout.timeout_seconds`].Value',
        '--output', 'text'
    )
    return ($result | Out-String).Trim()
}
