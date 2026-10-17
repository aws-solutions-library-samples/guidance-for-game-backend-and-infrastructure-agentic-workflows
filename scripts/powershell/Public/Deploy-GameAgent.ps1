function Deploy-GameAgent {
    <#
    .SYNOPSIS
        Deploys Game Agent infrastructure to AWS.
    .DESCRIPTION
        Full deployment matching deploy.sh: base infra, guardrails, prompts,
        account observability, AgentCore Runtime, CW delivery, observability stack,
        Knowledge Bases, seed KBs, wire KBs, frontend (Docker, or CodeBuild when
        Docker is unavailable), security.

        The AgentCore Runtime platform version comes from the shared
        GBAW_AGENTCORE_PLATFORM_VERSION environment setting (V1 by default, or
        V2), validated before any AWS change and applied after the final
        `agentcore launch`, exactly as in deploy.sh.
    .PARAMETER ProjectName
        Project name for resource naming. Default: "game-agent".
    .PARAMETER Region
        AWS region. Default: "us-west-2".
    .PARAMETER Profile
        AWS CLI profile. Default: reads from ui/.env.local or uses "default".
    .PARAMETER SkipFrontend
        Skip frontend steps (6-8). Without this switch the frontend image is built
        with local Docker when available, otherwise in the base stack's CodeBuild project.
    .PARAMETER ConfigureAccountObservability
        Opt in to account-wide X-Ray / CloudWatch Logs changes (trace segment
        destination, default indexing rule, shared Logs resource policy). Omitted
        by default so this repository's scripts make no account-wide Transaction
        Search settings change. Note that `agentcore launch` performs its own
        Transaction Search setup on every launch regardless of this switch (it
        may add a TransactionSearchXRayAccess resource policy whenever no policy
        already has that exact name, switch the trace segment destination to
        CloudWatchLogs, and set the Default indexing rule to 1%; each write also
        happens when its own read fails).
    .PARAMETER StopOnAccountObservabilityChange
        Fail-closed stop switch for operators who require no shared account change.
        When set, the deployment runs a read-only preflight before each
        `agentcore launch` and STOPS if the AgentCore starter toolkit would (or
        might) change account-wide X-Ray / CloudWatch Logs settings. Mirrors the
        shell GBAW_STOP_ON_ACCOUNT_OBSERVABILITY_CHANGE=true opt-in.
    .EXAMPLE
        Deploy-GameAgent
    .EXAMPLE
        Deploy-GameAgent -Profile demo -Region us-east-1
    .EXAMPLE
        Deploy-GameAgent -ConfigureAccountObservability
        Opts in to the account-wide X-Ray / CloudWatch Logs changes.
    #>
    [CmdletBinding(SupportsShouldProcess)]
    param(
        [string]$ProjectName = 'game-agent',
        [string]$Region = 'us-west-2',
        [string]$Profile,
        [switch]$SkipFrontend,
        [switch]$ConfigureAccountObservability,
        [switch]$StopOnAccountObservabilityChange
    )

    $ErrorActionPreference = 'Stop'

    # Honor the shell-equivalent opt-in environment variable when the switch is
    # not explicitly supplied, so both shells share one opt-in trigger. The
    # comparison is case-sensitive ('-ceq'), matching bash's exact 'true' check,
    # so 'TRUE' or 'True' does not opt in on one shell but not the other.
    if (-not $PSBoundParameters.ContainsKey('ConfigureAccountObservability') -and
        $env:GBAW_CONFIGURE_ACCOUNT_OBSERVABILITY -ceq 'true') {
        $ConfigureAccountObservability = $true
    }

    # Likewise honor the shell-equivalent fail-closed stop switch. Only the exact
    # value 'true' (case-sensitive) enables it, matching the shell path, which
    # treats 'TRUE', '1', and '' as off. The mapping lives in a shared helper so
    # it is testable in isolation.
    if (-not $PSBoundParameters.ContainsKey('StopOnAccountObservabilityChange') -and
        (Resolve-GameAgentStopSwitch -Value $env:GBAW_STOP_ON_ACCOUNT_OBSERVABILITY_CHANGE)) {
        $StopOnAccountObservabilityChange = $true
    }

    # Resolve the delivery retry knobs from the environment with the same bounds
    # the shell path enforces (attempts 1-20, delay 0-60). An out-of-range value
    # is clamped to the cap, matching the shell; a non-numeric or missing value
    # falls back to the function default.
    $deliveryRetryArgs = @{}
    $parsedAttempts = 0
    if ([int]::TryParse($env:GBAW_DELIVERY_MAX_ATTEMPTS, [ref]$parsedAttempts) -and $parsedAttempts -ge 1) {
        if ($parsedAttempts -gt 20) { $parsedAttempts = 20 }
        $deliveryRetryArgs['MaxAttempts'] = $parsedAttempts
    }
    $parsedDelay = 0
    if ([int]::TryParse($env:GBAW_DELIVERY_RETRY_SECONDS, [ref]$parsedDelay) -and $parsedDelay -ge 0) {
        if ($parsedDelay -gt 60) { $parsedDelay = 60 }
        $deliveryRetryArgs['RetrySeconds'] = $parsedDelay
    }

    # AgentCore Runtime platform version (V1 default, or V2), resolved with the
    # same rule as scripts/deploy.sh before any AWS change so an invalid value
    # stops the deployment immediately. Applied in Step 5b after the final
    # `agentcore launch` (the starter toolkit has no platform-version option).
    $agentCorePlatformVersion = Resolve-GameAgentPlatformVersion -Value $env:GBAW_AGENTCORE_PLATFORM_VERSION

    $repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '../../..')).Path
    $infraPath = Join-Path $repoRoot 'infrastructure/cloudformation'
    $backendPath = Join-Path $repoRoot 'backend'
    $uiPath = Join-Path $repoRoot 'ui'

    # Resolve profile
    $resolved = Resolve-GameAgentProfile -Profile $Profile
    $Profile = $resolved.Profile
    $profileArgs = $resolved.ProfileArgs

    # Optional IAM role path and permissions boundary for every role-creating
    # stack (GBAW_IAM_ROLE_PATH / GBAW_IAM_PERMISSIONS_BOUNDARY_ARN).
    $iamRoleParams = Get-GameAgentIamRoleParameters

    # Helper: run aws cli and throw on failure
    function Invoke-Aws {
        param([Parameter(ValueFromRemainingArguments)][string[]]$AwsArgs)
        $allArgs = $AwsArgs + $profileArgs
        $result = & aws @allArgs 2>&1
        if ($LASTEXITCODE -ne 0) { throw "aws $($allArgs -join ' ') failed: $result" }
        return $result
    }

    # Helper: deploy a CFN stack (matches bash `aws cloudformation deploy`)
    function Deploy-Stack {
        param([string]$StackName, [string]$TemplateFile, [string[]]$Params, [string]$Caps = 'CAPABILITY_NAMED_IAM')
        Write-GameAgentStatus "Deploying stack: $StackName..." -Type Info
        $deployArgs = @('cloudformation', 'deploy',
            '--template-file', $TemplateFile,
            '--stack-name', $StackName,
            '--capabilities', $Caps,
            '--region', $Region,
            '--no-fail-on-empty-changeset')
        if ($Params) { $deployArgs += '--parameter-overrides'; $deployArgs += $Params }
        $deployArgs += $profileArgs
        $output = & aws @deployArgs 2>&1
        if ($LASTEXITCODE -ne 0) { throw "Stack deploy failed for ${StackName}: $output" }
        Write-GameAgentStatus "Stack deployed: $StackName" -Type Success
    }

    # Helper: get CFN output value
    function Get-StackOutput {
        param([string]$StackName, [string]$OutputKey)
        $val = Invoke-Aws cloudformation describe-stacks `
            --stack-name $StackName --region $Region `
            --query "Stacks[0].Outputs[?OutputKey==``$OutputKey``].OutputValue" --output text
        return ($val | Out-String).Trim()
    }

    Write-Host ''
    Write-Host ('=' * 60) -ForegroundColor Cyan
    Write-GameAgentStatus 'Game Agent - Complete Deployment' -Type Info
    Write-Host ('=' * 60) -ForegroundColor Cyan
    Write-Host "Region:  $Region"
    Write-Host "Profile: $($Profile ?? 'default')"
    Write-Host "AgentCore Runtime platform version: $agentCorePlatformVersion"
    Write-Host "IAM role placement: $($iamRoleParams -join ' ')"
    Write-Host ''

    # ── Prerequisites ──
    Write-GameAgentStatus 'Checking prerequisites...' -Type Info
    foreach ($cmd in @('aws', 'uv', 'yq')) {
        if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
            throw "$cmd not found. Install it before running Deploy-GameAgent."
        }
    }
    if (-not (Get-Command jq -ErrorAction SilentlyContinue)) {
        Write-GameAgentStatus 'jq not found, attempting install...' -Type Warning
        if ($IsMacOS -and (Get-Command brew -ErrorAction SilentlyContinue)) {
            brew install jq
        } elseif ($IsWindows -and (Get-Command winget -ErrorAction SilentlyContinue)) {
            winget install jqlang.jq --accept-source-agreements --accept-package-agreements
        } elseif ($IsLinux -and (Get-Command apt-get -ErrorAction SilentlyContinue)) {
            sudo apt-get install -y jq
        } else {
            throw 'jq not found. Install manually: https://jqlang.github.io/jq/download/'
        }
    }

    $dockerAvailable = $false
    if ((Get-Command docker -ErrorAction SilentlyContinue) -and (-not $SkipFrontend)) {
        try { docker info 2>$null | Out-Null; if ($LASTEXITCODE -eq 0) { $dockerAvailable = $true } } catch {}
    }
    # Frontend image build mode, matching deploy.sh: local Docker when available,
    # otherwise the base stack's amd64 CodeBuild project.
    $frontendBuild = if ($SkipFrontend) { 'skip' } elseif ($dockerAvailable) { 'docker' } else { 'codebuild' }
    if ($frontendBuild -eq 'codebuild') {
        Write-GameAgentStatus 'Docker not available — the frontend image will be built in AWS CodeBuild (Step 6).' -Type Info
    } elseif ($frontendBuild -eq 'skip') {
        Write-GameAgentStatus '-SkipFrontend set — frontend steps (6-8) will be skipped.' -Type Warning
    }

    # Verify credentials
    $identity = (Invoke-Aws sts get-caller-identity --region $Region --output json) | ConvertFrom-Json
    Write-GameAgentStatus "Authenticated as: $($identity.Arn)" -Type Success
    Write-Host ''

    if (-not $PSCmdlet.ShouldProcess("Game Agent infrastructure in $Region", 'Deploy')) {
        Write-GameAgentStatus 'Deployment skipped (-WhatIf mode)' -Type Warning
        return
    }

    # ── Preflight: local dependency setup + runtime path guard (#517) ──
    # Install backend dependencies locally and verify the venv interpreter path
    # is bootable BEFORE any AWS-mutating command. agentcore launch (Step 2)
    # does not ship this venv's console scripts: the AgentCore starter toolkit
    # rebuilds a dependency bundle with its own `uv pip install --target` inside
    # the uv-selected project environment and zips that into dependencies.zip.
    # uv embeds the environment interpreter's absolute local path into each
    # console script's launcher line; the embedded basename is the longer of the
    # names uv may embed (`<env>/bin/python3` or `<env>/bin/python` depending on
    # the uv version), so the shared guard measures `<env>/bin/python3`. An
    # over-limit or space-bearing POSIX interpreter path makes uv emit a /bin/sh
    # trampoline that dies at exec in the container — silently, since deploy
    # still exits 0 and the control plane reaches READY. Running the guard here,
    # after local `uv sync` and before Step 1 (the first stack deploy), fails a
    # doomed deploy fast with zero AWS side effects. The shared guard does not
    # check native Windows hosts (tracked as a follow-up issue), so on a Windows
    # host it is a no-op.
    Write-GameAgentStatus 'Preflight: Installing backend dependencies...' -Type Info
    Push-Location $backendPath
    try {
        $uvSyncOutput = uv sync 2>&1
        if ($LASTEXITCODE -ne 0) {
            # uv prints blank lines between its diagnostic sections; render the
            # captured output as one block so Write-GameAgentStatus's mandatory
            # Message parameter is not bound to an empty string.
            $uvSyncText = ($uvSyncOutput | Out-String).TrimEnd()
            if ($uvSyncText) { Write-GameAgentStatus $uvSyncText -Type Error }
            throw "uv sync failed (exit code $LASTEXITCODE)"
        }
    } finally { Pop-Location }
    Write-GameAgentStatus 'Preflight: Verifying the runtime interpreter path is bootable...' -Type Info
    $runtimePathResult = Test-GameAgentRuntimePath -BackendPath $backendPath -RepoRoot $repoRoot
    if ($runtimePathResult.Skipped) {
        # The guard skipped the check on a native Windows host (out of scope;
        # see #610). Report the skip rather than claiming a portability result
        # nobody measured.
        Write-GameAgentStatus 'Runtime interpreter path not checked on native Windows (see #610)' -Type Info
    } else {
        Write-GameAgentStatus 'Runtime interpreter path is portable' -Type Success
    }
    Write-Host ''

    # ── Step 0: Download KB documentation ──
    Write-GameAgentStatus 'Step 0: Downloading KB documentation...' -Type Info
    Invoke-GameAgentKBDocDownload -Region $Region -ProfileArgs $profileArgs
    Write-Host ''

    # ── Step 0.5: Solution ID tracking stack (AWS Guidance deployment metrics) ──
    # Mirrors Step 0.5 in scripts/deploy.sh. The stack description carries the
    # Guidance ID, so a PowerShell deployment is counted like a bash one.
    Write-GameAgentStatus 'Step 0.5: Deploying Solution ID tracking stack...' -Type Info
    Deploy-Stack -StackName "$ProjectName-solution-tracking" `
        -TemplateFile (Join-Path $infraPath '00-solution-tracking.yaml')
    Write-GameAgentStatus 'Solution tracking deployed (SO9693)' -Type Success
    Write-Host ''

    # ── Step 1: Base infrastructure ──
    Write-GameAgentStatus 'Step 1: Deploying base infrastructure...' -Type Info

    # CostReportSnapshotTable encrypts with the AWS managed key alias/aws/dynamodb,
    # which KMS creates lazily on first use. In a Region where the account has
    # never used DynamoDB, the table creation itself creates the key and DynamoDB's
    # KMS validation can run before the new key is visible, so the base stack rolls
    # back (#842). Create the key and wait for it here, before the stack. The
    # pre-warm is best effort: it warns and continues, so a deployer without
    # kms:DescribeKey deploys as it did before.
    $invokeAwsForKms = New-GameAgentAwsInvoker -ProfileArgs $profileArgs -Label 'AWS KMS command'
    Initialize-GameAgentDynamoDbKmsKey `
        -Region $Region `
        -InvokeAws $invokeAwsForKms `
        -PollSeconds $env:GBAW_DYNAMODB_KMS_POLL_SECONDS

    # Source Control Connector: resolve the connector settings from the environment or
    # backend/.env.local so this PowerShell deployment produces the SAME connector config +
    # IAM state as scripts/deploy.sh. A local reader is used because the module's
    # Read-EnvVar helper is not defined until Step 1.6 (after this base-stack deploy).
    $scmEnvFile = Join-Path $backendPath '.env.local'
    $scmEnvContent = if (Test-Path $scmEnvFile) { Get-Content $scmEnvFile -Raw } else { '' }
    function Read-ScmSetting {
        param([string]$Name)
        # Prefer a process env var; fall back to backend/.env.local (matches bash).
        $envValue = [Environment]::GetEnvironmentVariable($Name)
        if ($envValue) { return $envValue.Trim() }
        if ($scmEnvContent -match "(?m)^$Name=(.+)$") { return $Matches[1].Trim() }
        return ''
    }
    $scmReadCredentialSecretArn = Read-ScmSetting 'GBAW_SCM_READ_CREDENTIAL_SECRET_ARN'
    $scmAuditLogGroup           = Read-ScmSetting 'GBAW_SCM_AUDIT_LOG_GROUP'

    # Normalize the enablement flag to a canonical 'true'/'false' using the same truthy set
    # as connector.config ({true,1,yes}, case-insensitive). A disabled deployment must carry
    # NO connector secret env var and NO connector secret IAM permission.
    $scmEnabledRaw = (Read-ScmSetting 'GBAW_SCM_CONNECTOR_ENABLED').ToLowerInvariant()
    $scmConnectorEnabled = if (@('true', '1', 'yes') -contains $scmEnabledRaw) { 'true' } else { 'false' }

    # The read-credential ARN is only delivered to the base stack (for the scoped
    # GetSecretValue grant) when the connector is enabled; disabled => empty so the
    # ScmReadCredentialActive condition is false and no secret permission is granted.
    $scmBaseReadArn = if ($scmConnectorEnabled -eq 'true') { $scmReadCredentialSecretArn } else { '' }

    $baseParams = @(
        "ProjectName=$ProjectName",
        "ScmReadCredentialSecretArn=$scmBaseReadArn",
        "ScmConnectorEnabled=$scmConnectorEnabled"
    )
    # Pass the audit log-group name only when configured, mirroring the bash guard.
    if ($scmAuditLogGroup) { $baseParams += "ScmAuditLogGroupName=$scmAuditLogGroup" }

    # Build the connector runtime env hashtable once (reused at both agentcore launch call
    # sites). Every GBAW_SCM_* tuning value is read the same way the bash loop reads them;
    # only non-empty values are emitted by New-GameAgentAgentCoreEnvArgs. The read-credential
    # ARN is included ONLY when the connector is enabled, so a disabled deployment carries no
    # connector secret env var (parity with the gated IAM grant).
    $scmRuntimeEnv = @{
        GBAW_SCM_CONNECTOR_ENABLED         = Read-ScmSetting 'GBAW_SCM_CONNECTOR_ENABLED'
        GBAW_SCM_PROVIDER                  = Read-ScmSetting 'GBAW_SCM_PROVIDER'
        GBAW_SCM_PROVIDER_BASE_URL         = Read-ScmSetting 'GBAW_SCM_PROVIDER_BASE_URL'
        GBAW_SCM_REPO_ALLOWLIST            = Read-ScmSetting 'GBAW_SCM_REPO_ALLOWLIST'
        GBAW_SCM_AUTHORIZED_GROUPS         = Read-ScmSetting 'GBAW_SCM_AUTHORIZED_GROUPS'
        GBAW_SCM_AUDIT_LOG_GROUP           = $scmAuditLogGroup
        GBAW_SCM_RATE_LIMIT_MAX            = Read-ScmSetting 'GBAW_SCM_RATE_LIMIT_MAX'
        GBAW_SCM_RATE_LIMIT_WINDOW_SECONDS = Read-ScmSetting 'GBAW_SCM_RATE_LIMIT_WINDOW_SECONDS'
        GBAW_SCM_PROVIDER_TIMEOUT_SECONDS  = Read-ScmSetting 'GBAW_SCM_PROVIDER_TIMEOUT_SECONDS'
        GBAW_SCM_RETRY_MAX_ATTEMPTS        = Read-ScmSetting 'GBAW_SCM_RETRY_MAX_ATTEMPTS'
        GBAW_SCM_MAX_FILES_PER_REQUEST     = Read-ScmSetting 'GBAW_SCM_MAX_FILES_PER_REQUEST'
        GBAW_SCM_MAX_CONTENT_BYTES         = Read-ScmSetting 'GBAW_SCM_MAX_CONTENT_BYTES'
    }
    if ($scmConnectorEnabled -eq 'true' -and $scmReadCredentialSecretArn) {
        $scmRuntimeEnv['GBAW_SCM_READ_CREDENTIAL_SECRET_ARN'] = $scmReadCredentialSecretArn
    }

    Deploy-Stack -StackName "$ProjectName-infrastructure" `
        -TemplateFile (Join-Path $infraPath '01-base-infrastructure.yaml') `
        -Params ($baseParams + $iamRoleParams)
    Write-Host ''

    # Resolve Cognito bindings for AgentCore JWT bearer authorization.
    $cognitoUserPoolId = Get-StackOutput "$ProjectName-infrastructure" 'UserPoolId'
    $cognitoClientId = Get-StackOutput "$ProjectName-infrastructure" 'UserPoolClientId'
    if (-not $cognitoUserPoolId -or $cognitoUserPoolId -eq 'None' -or -not $cognitoClientId -or $cognitoClientId -eq 'None') {
        throw 'Base stack did not export Cognito JWT configuration.'
    }
    $cognitoIssuer = "https://cognito-idp.${Region}.amazonaws.com/${cognitoUserPoolId}"
    $agentCoreAuthorizerConfig = @{
        customJWTAuthorizer = @{
            discoveryUrl = "${cognitoIssuer}/.well-known/openid-configuration"
            allowedClients = @($cognitoClientId)
        }
    } | ConvertTo-Json -Compress -Depth 4
    Write-GameAgentStatus 'Cognito JWT authorizer resolved' -Type Success
    Write-Host ''

    # Resolve the shared cost report snapshot table (#365). The base stack always
    # exports this output, so a missing value means a broken/stale stack — fail
    # closed rather than degrading to a process-local cache. Hosted deployments
    # require the shared store.
    $costSnapshotTableName = Get-StackOutput "$ProjectName-infrastructure" 'CostReportSnapshotTableName'
    if (-not $costSnapshotTableName -or $costSnapshotTableName -eq 'None') {
        throw 'Base stack did not export CostReportSnapshotTableName. Redeploy the base infrastructure stack so the shared cost report snapshot table exists.'
    }
    $costSnapshotRequired = 'true'
    $costSnapshotTtlSeconds = if ($env:GBAW_COST_SNAPSHOT_TTL_SECONDS) { $env:GBAW_COST_SNAPSHOT_TTL_SECONDS } else { '1800' }
    $ttlParsed = 0
    if (-not [int]::TryParse($costSnapshotTtlSeconds, [ref]$ttlParsed) -or $ttlParsed -lt 60 -or $ttlParsed -gt 86400) {
        throw "GBAW_COST_SNAPSHOT_TTL_SECONDS='$costSnapshotTtlSeconds' must be an integer in [60, 86400]."
    }
    Write-Host "   Cost snapshot table: $costSnapshotTableName"
    Write-Host "   Cost snapshot TTL:   ${costSnapshotTtlSeconds}s (required=$costSnapshotRequired)"
    Write-Host ''

    # ── Step 1.5: Guardrails ──
    Write-GameAgentStatus 'Step 1.5: Deploying Bedrock Guardrails...' -Type Info
    # SHA-256 of the template with line endings normalized to LF, matching
    # deploy.sh. A template change publishes a new Guardrail version (#782).
    $guardrailTemplate = Join-Path $infraPath '04-bedrock-guardrails.yaml'
    $guardrailTemplateText = [System.IO.File]::ReadAllText($guardrailTemplate) -replace "`r", ''
    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        $guardrailHash = $sha256.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($guardrailTemplateText))
    } finally {
        $sha256.Dispose()
    }
    $guardrailPolicyFingerprint = ([System.BitConverter]::ToString($guardrailHash) -replace '-', '').ToLowerInvariant()
    Deploy-Stack -StackName "$ProjectName-guardrails" `
        -TemplateFile $guardrailTemplate `
        -Params @("ProjectName=$ProjectName", "GuardrailPolicyFingerprint=$guardrailPolicyFingerprint")

    $guardrailId = Get-StackOutput "$ProjectName-guardrails" 'GuardrailId'
    # The runtime pins the published version, never the mutable DRAFT.
    $guardrailVersion = Get-StackOutput "$ProjectName-guardrails" 'GuardrailVersion'
    if ($guardrailId -and $guardrailId -ne 'None' -and $guardrailVersion -notmatch '^[1-9][0-9]*$') {
        throw "Guardrails stack output GuardrailVersion='$guardrailVersion' is not a published version number; refusing to fall back to DRAFT."
    }
    Write-GameAgentStatus "Guardrails deployed: $guardrailId (version $guardrailVersion)" -Type Success
    Write-Host ''

    # ── Step 1.6: Managed Prompts ──
    Write-GameAgentStatus 'Step 1.6: Deploying Bedrock Managed Prompts...' -Type Info
    $env:AWS_REGION = $Region
    if ($Profile) { $env:AWS_PROFILE = $Profile }
    Invoke-GameAgentPromptDeploy -Region $Region -ProfileArgs $profileArgs

    # Read prompt ARNs from backend/.env.local
    $envFile = Join-Path $backendPath '.env.local'
    $envContent = if (Test-Path $envFile) { Get-Content $envFile -Raw } else { '' }
    function Read-EnvVar { param([string]$Name) if ($envContent -match "(?m)^$Name=(.+)$") { $Matches[1].Trim() } else { '' } }
    $orchestratorPromptArn = Read-EnvVar 'GBAW_ORCHESTRATOR_PROMPT_ARN'
    $gameliftPromptArn     = Read-EnvVar 'GBAW_GAMELIFT_PROMPT_ARN'
    $eksPromptArn          = Read-EnvVar 'GBAW_EKS_PROMPT_ARN'
    $costPromptArn         = Read-EnvVar 'GBAW_COST_PROMPT_ARN'
    $sourceControlPromptArn = Read-EnvVar 'GBAW_SOURCE_CONTROL_PROMPT_ARN'
    Write-GameAgentStatus 'Managed Prompts deployed' -Type Success
    Write-Host ''

    # ── Step 1.7: Account-wide observability (scoped, opt-in) ──
    Write-GameAgentStatus 'Step 1.7: Account-wide observability...' -Type Info
    Invoke-GameAgentAccountObservability -Region $Region -ProfileArgs $profileArgs -ConfigureAccountObservability:$ConfigureAccountObservability -StopOnAccountObservabilityChange:$StopOnAccountObservabilityChange
    Write-Host ''

    # When the fail-closed stop switch is set, run the preflight ONCE up front so
    # a predicted (or unknown) account-wide change halts the deploy before the
    # AgentCore, Knowledge Base, and observability steps — not partway through.
    # The per-launch guards below still run; they re-check immediately before
    # each launch and can still halt if a later read fails. Mirrors the early
    # stop-switch preflight in scripts/deploy.sh.
    if ($StopOnAccountObservabilityChange) {
        Write-GameAgentStatus 'Stop switch set: running the toolkit Transaction Search preflight before Step 2...' -Type Info
        Assert-GameAgentTransactionSearchPreflight -Region $Region -ProfileArgs $profileArgs -StopOnAccountObservabilityChange:$StopOnAccountObservabilityChange
        Write-Host ''
    }

    # ── Step 2: AgentCore Runtime ──
    Write-GameAgentStatus 'Step 2: Launching AgentCore Runtime...' -Type Info
    Push-Location $backendPath
    try {
        Write-GameAgentStatus 'Installing backend dependencies...' -Type Info
        # This re-sync is idempotent and keeps Step 2 self-contained; the
        # runtime path guard runs in the earlier preflight block.
        $uvSyncOutput = uv sync 2>&1
        if ($LASTEXITCODE -ne 0) {
            # uv prints blank lines between its diagnostic sections; render the
            # captured output as one block so Write-GameAgentStatus's mandatory
            # Message parameter is not bound to an empty string.
            $uvSyncText = ($uvSyncOutput | Out-String).TrimEnd()
            if ($uvSyncText) { Write-GameAgentStatus $uvSyncText -Type Error }
            throw "uv sync failed (exit code $LASTEXITCODE)"
        }

        # Resolve both model roles through the canonical Python configuration.
        $settingsLoader = Join-Path $repoRoot 'config/load_deployment_settings.py'
        $modelSettingsJson = (uv run python $settingsLoader --format json --models-only) | Out-String
        if ($LASTEXITCODE -ne 0) { throw "model settings resolution failed (exit code $LASTEXITCODE)" }
        $modelSettings = $modelSettingsJson | ConvertFrom-Json
        $orchestratorModelId = $modelSettings.GBAW_ORCHESTRATOR_MODEL_ID
        $specialistModelId = $modelSettings.GBAW_SPECIALIST_MODEL_ID
        Write-Host "   Orchestrator model: $orchestratorModelId"
        Write-Host "   Specialist model:   $specialistModelId"

        $identitySettingsJson = (uv run python $settingsLoader --format json --identity-only) | Out-String
        if ($LASTEXITCODE -ne 0) { throw "identity settings resolution failed (exit code $LASTEXITCODE)" }
        $identitySettings = $identitySettingsJson | ConvertFrom-Json
        $tenantId = $identitySettings.GBAW_TENANT_ID
        $workspaceId = $identitySettings.GBAW_WORKSPACE_ID
        Write-Host "   Tenant binding:      $tenantId"
        Write-Host "   Workspace binding:   $workspaceId"

        $agentCoreEnvArgs = New-GameAgentAgentCoreEnvArgs `
            -OrchestratorModelId $orchestratorModelId `
            -SpecialistModelId $specialistModelId `
            -GuardrailId $guardrailId `
            -GuardrailVersion $guardrailVersion `
            -OrchestratorPromptArn $orchestratorPromptArn `
            -GameLiftPromptArn $gameliftPromptArn `
            -EksPromptArn $eksPromptArn `
            -CostPromptArn $costPromptArn `
            -SourceControlPromptArn $sourceControlPromptArn `
            -ScmEnv $scmRuntimeEnv `
            -TenantId $tenantId `
            -WorkspaceId $workspaceId `
            -CostSnapshotTableName $costSnapshotTableName `
            -CostSnapshotRequired $costSnapshotRequired `
            -CostSnapshotTtlSeconds $costSnapshotTtlSeconds
        $agentCoreEnvArgs += @(
            '-env', "GBAW_COGNITO_ISSUER=$cognitoIssuer",
            '-env', "GBAW_COGNITO_CLIENT_ID=$cognitoClientId"
        )

        $executionRoleArn = Get-StackOutput "$ProjectName-infrastructure" 'AgentCoreExecutionRoleArn'
        Write-Host "Using execution role: $executionRoleArn"

        # Pre-created CodeBuild role, so the starter toolkit never creates its own
        # at the root IAM path without a permissions boundary.
        $codeBuildRoleArn = Get-StackOutput "$ProjectName-infrastructure" 'AgentCoreCodeBuildRoleArn'
        if (-not $codeBuildRoleArn -or $codeBuildRoleArn -eq 'None') {
            throw 'Base stack did not export AgentCoreCodeBuildRoleArn. Redeploy the base infrastructure stack.'
        }
        Write-Host "Using CodeBuild role: $codeBuildRoleArn"

        # Export requirements.txt from uv.lock
        Write-GameAgentStatus 'Exporting requirements.txt...' -Type Info
        uv export --format requirements-txt --no-dev --no-hashes --output-file requirements.txt.tmp 2>$null
        if ($LASTEXITCODE -ne 0) { throw "uv export failed (exit code $LASTEXITCODE)" }
        $oldDeps = if (Test-Path requirements.txt) { (Get-Content requirements.txt | Where-Object { $_ -notmatch '^#|^\s*$' }) -join "`n" } else { '' }
        $newDeps = (Get-Content requirements.txt.tmp | Where-Object { $_ -notmatch '^#|^\s*$' }) -join "`n"
        if ($oldDeps -ne $newDeps) {
            Write-GameAgentStatus 'requirements.txt out of sync, updating...' -Type Warning
            # `uv export` already writes a complete, correct file (its own 2-line
            # header + full dependency list), so use it as-is. The previous
            # `-TotalCount 21` header copy assumed a 21-line header and duplicated
            # the first ~19 packages.
            Move-Item requirements.txt.tmp requirements.txt -Force
        } else {
            Remove-Item requirements.txt.tmp -ErrorAction SilentlyContinue
        }
        Write-GameAgentStatus 'requirements.txt verified' -Type Success

        # Configure or skip
        $existingRuntime = ''
        if (Test-Path '.bedrock_agentcore.yaml') {
            $existingRuntime = (yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_arn' .bedrock_agentcore.yaml 2>$null) | Out-String
            $existingRuntime = $existingRuntime.Trim()
            if ($existingRuntime -eq 'null') { $existingRuntime = '' }
        }

        Write-GameAgentStatus 'Configuring AgentCore Cognito JWT authorization...' -Type Info
        uv run agentcore configure `
            --entrypoint agentcore_main.py `
            --name gameagentruntime `
            --region $Region `
            --execution-role $executionRoleArn `
            --code-build-execution-role $codeBuildRoleArn `
            --requirements-file requirements.txt `
            --authorizer-config $agentCoreAuthorizerConfig `
            --request-header-allowlist Authorization `
            --non-interactive
        if ($LASTEXITCODE -ne 0) { throw "agentcore configure failed (exit code $LASTEXITCODE)" }

        # Note: no Dockerfile patching needed for MCP servers. ccapi-mcp-server (which
        # needed a writable .schemas dir) was replaced by aws-api-mcp-server, whose
        # log/working-dir are redirected to /tmp via environment variables in
        # utils/mcp_client_factory.create_mcp_client (no filesystem patch needed).

        # Launch or skip
        if (-not $existingRuntime) {
            Write-GameAgentStatus 'Launching new AgentCore Runtime (CodeBuild)...' -Type Info
            # Preflight: predict (read-only) which account-wide X-Ray / CloudWatch
            # Logs settings the AgentCore starter toolkit would change during this
            # launch, and honor the fail-closed stop switch before launching.
            Assert-GameAgentTransactionSearchPreflight -Region $Region -ProfileArgs $profileArgs -StopOnAccountObservabilityChange:$StopOnAccountObservabilityChange
            uv run agentcore launch --auto-update-on-conflict @agentCoreEnvArgs
            if ($LASTEXITCODE -ne 0) { throw "agentcore launch failed (exit code $LASTEXITCODE)" }
            Start-Sleep -Seconds 10
        } else {
            Write-GameAgentStatus "Runtime already exists: $existingRuntime" -Type Info
        }

        $runtimeArn = ((yq eval '.agents.gameagentruntime.bedrock_agentcore.agent_arn' .bedrock_agentcore.yaml) | Out-String).Trim()
        $runtimeId = $runtimeArn.Split('/')[-1]
        Write-GameAgentStatus "AgentCore Runtime ready: $runtimeId" -Type Success
        Write-Host ''

        # ── Step 2b: CloudWatch delivery for runtime traces ──
        Write-GameAgentStatus 'Step 2b: Ensuring CloudWatch delivery for runtime traces...' -Type Info
        $deliveryInvoker = New-GameAgentAwsInvoker -ProfileArgs $profileArgs -Label 'AWS delivery command'
        Invoke-GameAgentTraceDeliveryGated `
            -RuntimeId $runtimeId `
            -RuntimeArn $runtimeArn `
            -Region $Region `
            -InvokeAws $deliveryInvoker `
            @deliveryRetryArgs
        Write-GameAgentStatus 'Runtime traces delivery configured' -Type Success
        Write-Host ''
    } finally { Pop-Location }

    # ── Step 3: Observability stack ──
    Write-GameAgentStatus 'Step 3: Deploying observability stack...' -Type Info
    Deploy-Stack -StackName "$ProjectName-observability" `
        -TemplateFile (Join-Path $infraPath '03-agentcore-observability.yaml') `
        -Params @("ProjectName=$ProjectName", "RuntimeId=$runtimeId")
    Write-Host ''

    # ── Step 4: Knowledge Bases ──
    Write-GameAgentStatus 'Step 4: Deploying Knowledge Bases...' -Type Info
    Invoke-GameAgentKBDeploy -Region $Region -ProfileArgs $profileArgs -ProjectName $ProjectName -IamRoleParams $iamRoleParams
    Write-Host ''

    # ── Step 5: Seed Knowledge Bases ──
    Write-GameAgentStatus 'Step 5: Seeding Knowledge Bases...' -Type Info
    foreach ($kb in @('gamelift', 'eks', 'cost')) {
        Invoke-GameAgentKBSeed -KBName $kb -Region $Region -ProfileArgs $profileArgs -ProjectName $ProjectName
    }
    Write-GameAgentStatus 'Knowledge Bases seeded' -Type Success
    Write-Host ''

    # ── Step 5b: Wire KB IDs to AgentCore Runtime ──
    Write-GameAgentStatus 'Step 5b: Wiring Knowledge Bases to AgentCore Runtime...' -Type Info
    Push-Location $backendPath
    try {
        # Re-read env file after deploy-kb.sh updated it
        $envContent = if (Test-Path '.env.local') { Get-Content '.env.local' -Raw } else { '' }
        $gameliftKbId = Read-EnvVar 'GBAW_GAMELIFT_KB_ID'
        $eksKbId      = Read-EnvVar 'GBAW_EKS_KB_ID'
        $costKbId     = Read-EnvVar 'GBAW_COST_KB_ID'

        if ($gameliftKbId) { Write-Host "   GameLift KB: $gameliftKbId" }
        if ($eksKbId) { Write-Host "   EKS KB:      $eksKbId" }
        if ($costKbId) { Write-Host "   Cost KB:     $costKbId" }

        # Always pass the complete resolved environment so model-only updates
        # are applied and optional service settings are preserved together.
        $agentCoreEnvArgs = New-GameAgentAgentCoreEnvArgs `
            -OrchestratorModelId $orchestratorModelId `
            -SpecialistModelId $specialistModelId `
            -GuardrailId $guardrailId `
            -GuardrailVersion $guardrailVersion `
            -OrchestratorPromptArn $orchestratorPromptArn `
            -GameLiftPromptArn $gameliftPromptArn `
            -EksPromptArn $eksPromptArn `
            -CostPromptArn $costPromptArn `
            -SourceControlPromptArn $sourceControlPromptArn `
            -GameLiftKbId $gameliftKbId `
            -EksKbId $eksKbId `
            -CostKbId $costKbId `
            -ScmEnv $scmRuntimeEnv `
            -TenantId $tenantId `
            -WorkspaceId $workspaceId `
            -CostSnapshotTableName $costSnapshotTableName `
            -CostSnapshotRequired $costSnapshotRequired `
            -CostSnapshotTtlSeconds $costSnapshotTtlSeconds
        $agentCoreEnvArgs += @(
            '-env', "GBAW_COGNITO_ISSUER=$cognitoIssuer",
            '-env', "GBAW_COGNITO_CLIENT_ID=$cognitoClientId"
        )
        # Preflight again: --auto-update-on-conflict updates the existing runtime,
        # and the toolkit re-runs its account-wide Transaction Search step on
        # every launch.
        Assert-GameAgentTransactionSearchPreflight -Region $Region -ProfileArgs $profileArgs -StopOnAccountObservabilityChange:$StopOnAccountObservabilityChange
        # On platform version V2 a create or update takes several minutes, and an
        # update issued before the runtime reaches a terminal status fails with
        # ConflictException. Wait (read-only) before the launch below updates it.
        Write-GameAgentStatus 'Waiting for the AgentCore Runtime to reach a terminal status...' -Type Info
        Invoke-GameAgentPlatformVersion -RuntimeId $runtimeId -Region $Region -WaitOnly
        uv run agentcore launch --auto-update-on-conflict @agentCoreEnvArgs
        if ($LASTEXITCODE -ne 0) { throw "agentcore launch (runtime environment update) failed (exit code $LASTEXITCODE)" }
        Write-GameAgentStatus 'AgentCore Runtime updated with role models and available service configuration' -Type Success

        # Converge on the requested platform version after the final launch. The
        # shared helper reads the runtime and sends back every other field
        # unchanged, makes no update when the version already matches, and fails
        # closed on any error. An update without platformVersion (as
        # `agentcore launch` sends) keeps the current version, so later launches
        # do not undo this step.
        Write-GameAgentStatus "Applying AgentCore Runtime platform version $agentCorePlatformVersion..." -Type Info
        Invoke-GameAgentPlatformVersion -RuntimeId $runtimeId -Region $Region -PlatformVersion $agentCorePlatformVersion

        # ── Step 5c: Post-launch Transaction Search recheck (read-only) ──
        # agentcore launch performs its own Transaction Search enable on every
        # launch (Step 2 only on a first deploy, and Step 5b). A first-time API
        # enable does not complete it ('aws/spans' is created only by the console
        # or a destination toggle). Running this after the run's final launch
        # reports whether spans can flow. The recheck runs in a child scope with
        # a local 'Continue' preference so a redirected native stderr cannot
        # become a terminating error on PowerShell 7.0/7.1, and the whole call is
        # wrapped in try/catch so any terminating error (for example a throw or a
        # parameter-binding error) is downgraded to a non-blocking warning rather
        # than propagating through the finally and failing the deploy — matching
        # the shell call site's '|| true'. The surrounding 'Stop' preference is
        # unaffected for the frontend steps that follow.
        Write-GameAgentStatus 'Step 5c: Rechecking Transaction Search state...' -Type Info
        try {
            & {
                $ErrorActionPreference = 'Continue'
                Invoke-GameAgentAccountObservability -Region $Region -ProfileArgs $profileArgs -ReportOnly
            }
        } catch {
            Write-GameAgentStatus "Post-launch Transaction Search recheck could not complete: $_" -Type Warning
        }
    } finally { Pop-Location }
    Write-Host ''

    # ── Steps 6-8: Frontend ──
    $frontendUrl = ''
    if ($frontendBuild -ne 'skip') {
        # Step 6: Build and push frontend container
        Write-GameAgentStatus "Step 6: Building and pushing frontend container ($frontendBuild)..." -Type Info
        Push-Location $uiPath
        try {
            $frontendEcrRepo = Get-StackOutput "$ProjectName-infrastructure" 'FrontendRepositoryUri'
            Write-Host "Frontend ECR: $frontendEcrRepo"

            if ($frontendBuild -eq 'docker') {
                $ecrPassword = Invoke-Aws ecr get-login-password --region $Region
                $ecrPassword | docker login --username AWS --password-stdin $frontendEcrRepo
                docker build --platform linux/amd64 -t "${frontendEcrRepo}:latest" .
                docker push "${frontendEcrRepo}:latest"
            } else {
                $frontendImageTag = "deploy-$((git -C $repoRoot rev-parse --short HEAD 2>$null) ?? 'manual')-$(Get-Date -Format 'yyyyMMddHHmmss')"
                Invoke-GameAgentFrontendCodeBuild -Region $Region -ProfileArgs $profileArgs -ProjectName $ProjectName -ImageTag $frontendImageTag
            }
            Write-GameAgentStatus 'Frontend container pushed' -Type Success

            # Step 6b: SBOM generation (needs the image in the local Docker daemon)
            if ($frontendBuild -ne 'docker') {
                Write-GameAgentStatus 'Skipping SBOM generation (image was built in CodeBuild)' -Type Info
            } elseif (Get-Command syft -ErrorAction SilentlyContinue) {
                Write-GameAgentStatus 'Step 6b: Generating SBOMs...' -Type Info
                $sbomScript = Join-Path $repoRoot 'scripts/generate-sbom.sh'
                bash $sbomScript "${frontendEcrRepo}:latest"
                Write-GameAgentStatus 'SBOMs generated' -Type Success
            } else {
                Write-GameAgentStatus 'Syft not installed, skipping SBOM generation' -Type Warning
            }
        } finally { Pop-Location }
        Write-Host ''

        # Step 7: Deploy frontend
        Write-GameAgentStatus 'Step 7: Deploying frontend...' -Type Info
        # ECS creates its service-linked role on first use. In an account that
        # has never used ECS, the new role is not yet usable when ECS Express
        # assumes it, and the frontend stack fails and rolls back (#772). Create
        # it first and let it propagate; a failure throws before the stack deploy.
        $invokeAwsForIam = New-GameAgentAwsInvoker -ProfileArgs $profileArgs -Label 'AWS IAM command'
        Initialize-GameAgentServiceLinkedRole `
            -ServiceName 'ecs.amazonaws.com' `
            -RoleName 'AWSServiceRoleForECS' `
            -Region $Region `
            -InvokeAws $invokeAwsForIam `
            -PropagationSeconds $env:GBAW_SLR_PROPAGATION_SECONDS `
            -PollSeconds $env:GBAW_SLR_POLL_SECONDS

        # Frontend subnets, matching deploy.sh: GBAW_FRONTEND_SUBNET_IDS, else the
        # default VPC, else a small public VPC for the frontend.
        $frontendSubnetIds = $env:GBAW_FRONTEND_SUBNET_IDS
        if (-not $frontendSubnetIds) {
            $envLocal = Join-Path $uiPath '.env.local'
            if (Test-Path $envLocal) {
                $m = Select-String -Path $envLocal -Pattern '^GBAW_FRONTEND_SUBNET_IDS=(.*)$' | Select-Object -Last 1
                if ($m) { $frontendSubnetIds = $m.Matches[0].Groups[1].Value -replace '\s', '' }
            }
        }
        if (-not $frontendSubnetIds) {
            $defaultVpc = ((Invoke-Aws ec2 describe-vpcs --filters Name=is-default,Values=true --region $Region `
                --query 'Vpcs[0].VpcId' --output text) | Out-String).Trim()
            if (-not $defaultVpc -or $defaultVpc -eq 'None') {
                Write-GameAgentStatus "No default VPC in $Region; deploying a frontend VPC with two public subnets..." -Type Info
                Deploy-Stack -StackName "$ProjectName-frontend-network" `
                    -TemplateFile (Join-Path $infraPath '06-frontend-network.yaml') `
                    -Params @("ProjectName=$ProjectName")
                $frontendSubnetIds = Get-StackOutput "$ProjectName-frontend-network" 'PublicSubnetIds'
                if (-not $frontendSubnetIds -or $frontendSubnetIds -eq 'None') {
                    throw 'Frontend network stack did not export PublicSubnetIds.'
                }
            }
        }

        Deploy-Stack -StackName "$ProjectName-frontend" `
            -TemplateFile (Join-Path $infraPath '02-frontend-ecs-express.yaml') `
            -Params @(
                "ProjectName=$ProjectName",
                "RuntimeId=$runtimeId",
                "TenantId=$tenantId",
                "WorkspaceId=$workspaceId",
                "SubnetIds=$frontendSubnetIds"
            )

        $frontendUrl = ConvertTo-GameAgentFrontendUrl -ServiceUrl (Get-StackOutput "$ProjectName-frontend" 'ServiceUrl')
        Write-GameAgentStatus "Frontend deployed: $frontendUrl" -Type Success
        Write-Host ''

        # Step 7b: App observability
        Write-GameAgentStatus 'Step 7b: Setting log retention on auto-created log groups...' -Type Info
        Invoke-GameAgentAppObservability -RuntimeId $runtimeId -Region $Region -ProfileArgs $profileArgs -ProjectName $ProjectName
        Write-Host ''

        # Step 8: Security infrastructure
        Write-GameAgentStatus 'Step 8: Deploying security infrastructure...' -Type Info
        $frontendAlbArn = Get-StackOutput "$ProjectName-frontend" 'LoadBalancerArn'
        Write-Host "   ALB ARN: $frontendAlbArn"

        Deploy-Stack -StackName "$ProjectName-security" `
            -TemplateFile (Join-Path $infraPath '05-security-infrastructure.yaml') `
            -Params (@("ProjectName=$ProjectName", "FrontendResourceArn=$frontendAlbArn", "RateLimitPerIP=2000", "AuthAdminRateLimitPerIP=100", "CloudTrailRetentionDays=90", "AIChatMode=true") + $iamRoleParams)

        # Enable Inspector
        Write-GameAgentStatus 'Step 8b: Enabling AWS Inspector for ECR scanning...' -Type Info
        try { Invoke-Aws inspector2 enable --resource-types ECR --region $Region | Out-Null }
        catch { Write-GameAgentStatus 'Inspector could not be enabled (may not be available)' -Type Warning }

        # ECS Express owns the ALB lifecycle and can leave a different WebACL
        # active after a frontend update. Reassert the project ACL, tolerate
        # bounded WAF propagation delays, and verify its required rules.
        Write-GameAgentStatus 'Step 8c: Reconciling WAF association...' -Type Info
        $wafAclArn = Get-StackOutput "$ProjectName-security" 'WebACLArn'
        $invokeAwsForWaf = New-GameAgentAwsInvoker -ProfileArgs $profileArgs -Label 'AWS WAF command'
        Invoke-GameAgentWafReconciliation `
            -ExpectedWebAclArn $wafAclArn `
            -ResourceArn $frontendAlbArn `
            -Region $Region `
            -InvokeAws $invokeAwsForWaf

        Write-GameAgentStatus 'Security infrastructure deployed' -Type Success
        Write-Host ''
    } else {
        Write-GameAgentStatus 'Steps 6-8: Skipped (-SkipFrontend)' -Type Warning
        Write-Host ''
    }

    # ── Summary ──
    Write-Host ('=' * 60) -ForegroundColor Green
    if ($frontendBuild -ne 'skip') {
        Write-GameAgentStatus 'Deployment Complete!' -Type Success
    } else {
        Write-GameAgentStatus 'Deployment Partially Complete (backend only)' -Type Warning
    }
    Write-Host ('=' * 60) -ForegroundColor Green
    Write-Host ''

    if ($frontendUrl) { Write-Host "Frontend: $frontendUrl" -ForegroundColor Green; Write-Host '' }

    Write-Host 'Infrastructure IDs:' -ForegroundColor Cyan
    Write-Host "   Runtime ID:   $runtimeId"
    Write-Host "   Platform:     $agentCorePlatformVersion"
    Write-Host "   Guardrail ID: $guardrailId"
    Write-Host "   GameLift KB:  $gameliftKbId"
    Write-Host "   EKS KB:       $eksKbId"
    Write-Host "   Cost KB:      $costKbId"
    Write-Host ''

    if ($frontendBuild -ne 'skip') {
        Write-Host 'Next Steps:' -ForegroundColor Cyan
        Write-Host "   1. Create admin user: Add-GameAgentAdmin -Profile $($Profile ?? 'default')"
        Write-Host "   2. Access frontend: $frontendUrl"
    } else {
        Write-Host 'Frontend was not deployed (-SkipFrontend).' -ForegroundColor Yellow
    }
    Write-Host ''
}
