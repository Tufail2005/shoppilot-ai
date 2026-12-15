[CmdletBinding()]
param(
    [ValidateSet('Verify', 'Live', 'All', 'Fresh', 'Targeted', 'Browser', 'DockerApi', 'MemoryLive', 'AgentLive', 'ToolsLive', 'TicketRollback', 'TicketRollbackFinancial', 'TicketLive', 'Phase13Live', 'Phase13Rollback', 'Phase13Manual', 'Phase14Rollback', 'Phase14Upgrade', 'Phase14Live', 'RagEval', 'RagEvalLive', 'RagEvalEmbeddings', 'AgentEval', 'AgentEvalLive', 'Eval', 'Phase16Upgrade', 'Phase16Rollback', 'Phase18Upgrade', 'Phase18Rollback', 'Phase23Upgrade')]
    [string]$Mode = 'Verify',
    [ValidateRange(1000, 10000)]
    [int]$PortOffset = 1000,
    [switch]$Offline,
    [string[]]$TestPath = @(),
    [switch]$DockerWeb,
    [switch]$OverviewBrowser,
    [switch]$ToolRecheck,
    [switch]$TicketKnowledgeOnly,
    [string]$EvaluationArtifact,
    [string]$EvaluationArtifactDir,
    [switch]$EvaluationSmokeFail
)

$ErrorActionPreference = 'Stop'
if ($OverviewBrowser -and $Mode -ne 'Browser') {
    throw '-OverviewBrowser requires Browser mode.'
}
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..\..')).Path
$apiDir = Join-Path $repo 'services\api'
$python = Join-Path $apiDir '.venv\Scripts\python.exe'
$prep = Join-Path $PSScriptRoot 'prepare_phase610_stack.py'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Create the services/api .venv and install the backend test dependencies first.'
}
Get-Command npx.cmd -ErrorAction Stop | Out-Null
$ragEvaluation = $Mode -in @('RagEval', 'RagEvalLive', 'RagEvalEmbeddings')
$liveRagEvaluation = $Mode -in @('RagEvalLive', 'RagEvalEmbeddings')
$agentEvaluation = $Mode -in @('AgentEval', 'AgentEvalLive')
$integratedEvaluation = $Mode -eq 'Eval'
$liveEvaluation = $liveRagEvaluation -or $Mode -eq 'AgentEvalLive'
if (($ragEvaluation -or $agentEvaluation) -and -not $EvaluationArtifact) {
    throw 'Specify an explicit -EvaluationArtifact path.'
}
if ($integratedEvaluation -and -not $EvaluationArtifactDir) {
    throw 'Specify an explicit -EvaluationArtifactDir for the integrated evaluation run.'
}
if ($EvaluationArtifact) { $EvaluationArtifact = [IO.Path]::GetFullPath($EvaluationArtifact) }
if ($EvaluationArtifactDir) { $EvaluationArtifactDir = [IO.Path]::GetFullPath($EvaluationArtifactDir) }
if ($integratedEvaluation -and
    (Test-Path -LiteralPath (Join-Path $EvaluationArtifactDir 'run.json') -PathType Leaf)) {
    throw 'The integrated evaluation artifact directory already holds a run. Choose a new directory.'
}
if ($liveEvaluation -and (
    $env:PHASE15_LIVE -ne '1' -or $env:PHASE15_QUOTA_CONFIRMED -ne '1' -or
    -not $env:PHASE15_EVAL_GEMINI_KEY
)) {
    throw 'Live evaluation requires explicit opt-in, reviewed disposable quota and a dedicated evaluation key.'
}

$projectId = 'shoppilot_phase610_' + [guid]::NewGuid().ToString('N').Substring(0, 12)
$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$scratch = Join-Path $tempRoot $projectId
$scratchSupabase = Join-Path $scratch 'supabase'
$scratchMigrations = Join-Path $scratchSupabase 'migrations'
$scratchConfig = Join-Path $scratchSupabase 'config.toml'
$dbPort = 54322 + $PortOffset
$httpPort = 54321 + $PortOffset
$cli = @('--yes')
if ($Offline) { $cli += '--offline' }
$cli += 'supabase@3.4.0'
$envKeys = @(
    'TEST_SUPABASE_DB_PORT', 'TEST_SUPABASE_HTTP_PORT', 'TEST_STACK_ID',
    'TEST_DATABASE_URL', 'TEST_ADMIN_DATABASE_URL', 'TEST_SUPABASE_SERVICE_ROLE_KEY',
    'PYTHONDONTWRITEBYTECODE', 'RAG_ACCEPTANCE', 'KB_LIVE_GEMINI',
    'INGESTION_RECOVERY_INTERVAL_SECONDS', 'E2E_ANON_KEY', 'MEMORY_LIVE', 'AGENT_LIVE', 'TOOLS_LIVE',
    'TOOLS_LIVE_RECHECK', 'PYTHONIOENCODING', 'TICKET_LIVE', 'TICKET_LIVE_KNOWLEDGE_ONLY', 'PHASE13_LIVE', 'PHASE14_LIVE',
    'GEMINI_API_KEY', 'GEMINI_SHARED_BUDGET'
)
$savedEnv = @{}
if ($ragEvaluation -or $agentEvaluation -or $integratedEvaluation) {
    $envKeys += @(
        'PHASE15_EVAL_MODE', 'PHASE15_EVAL_ARTIFACT', 'PHASE15_SMOKE_FAIL',
        'GEMINI_RETRY_MAX_ATTEMPTS',
        'GEMINI_EMBEDDING_TIMEOUT_SECONDS', 'GEMINI_GENERATION_TIMEOUT_SECONDS'
    )
}
foreach ($key in $envKeys) {
    $savedEnv[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
}

function Invoke-TestPython {
    & $python @args
    if ($LASTEXITCODE -ne 0) {
        throw "Disposable verification command failed with exit code $LASTEXITCODE."
    }
}

function Invoke-IsolatedSupabase {
    $output = & npx.cmd @cli @args --workdir $scratch
    if ($LASTEXITCODE -ne 0) {
        if ($args[0] -eq 'start') {
            $output | Select-String -Pattern 'failed to (start|create|pull)|Error response from daemon' |
                ForEach-Object { Write-Host ($_.Line -replace 'postgres(?:ql)?://\S+', '[redacted DSN]') }
        }
        if ($args[0] -eq 'migration') {
            $output | ForEach-Object { Write-Host ($_ -replace 'postgres(?:ql)?://\S+', '[redacted DSN]') }
        }
        throw "Disposable Supabase command failed with exit code $LASTEXITCODE."
    }
    $output
}

$ownsScratch = $false
$startAttempted = $false
try {
    New-Item -ItemType Directory -Path $scratch -ErrorAction Stop | Out-Null
    $ownsScratch = $true
    New-Item -ItemType Directory -Path $scratchMigrations -Force | Out-Null
    $localConfig = Get-Content -LiteralPath (Join-Path $repo 'supabase\config.toml') -Raw
    $localConfig = [regex]::Replace(
        $localConfig, '(?m)^project_id = "[^"]+"', "project_id = `"$projectId`""
    )
    $localConfig = [regex]::Replace(
        $localConfig, '(?m)^(port|shadow_port|inspector_port) = (\d+)',
        { param($match) $match.Groups[1].Value + ' = ' + ([int]$match.Groups[2].Value + $PortOffset) }
    )
    $seedPattern = '(?m)(^\[db\.seed\]\r?\n(?:#[^\r\n]*\r?\n)*enabled = )true'
    $localConfig = [regex]::Replace($localConfig, $seedPattern, '${1}false')
    if ($localConfig -notmatch '(?m)^\[db\.seed\]\r?\n(?:#[^\r\n]*\r?\n)*enabled = false') {
        throw 'Could not disable automatic seeding in the disposable configuration.'
    }
    [IO.File]::WriteAllText($scratchConfig, $localConfig)

    $m4 = '20261125120000_phase_6_9_3_m4_remove_legacy_support_agent.sql'
    $claims = '20261126120000_phase_6_12_ingestion_claims.sql'
    $phase8 = '20261128100000_phase_8_ticket_creation_idempotency.sql'
    $phase9 = '20261129090000_phase_9_checkpoints.sql'
    $phase11 = '20261130100000_phase_11_chat_tools.sql'
    $phase12 = '20261130111000_phase_12_return_refund_facts.sql'
    $phase13Review = '20261201090000_phase_13_escalation_review.sql'
    $phase13Decisions = '20261201120000_phase_13_human_decisions.sql'
    $phase13Handoff = '20261201150000_phase_13_human_handoff.sql'
    $phase13Clarification = '20261201180000_phase_13_customer_clarification.sql'
    $migrations = Get-ChildItem -LiteralPath (Join-Path $repo 'supabase\migrations') -Filter '*.sql' -File
    if ($m4 -notin $migrations.Name) { throw 'The existing M4 migration is required.' }
    if ($claims -notin $migrations.Name) { throw 'The Phase 6.12 migration is required.' }
    foreach ($migration in ($migrations | Where-Object { $Mode -eq 'Fresh' -or $_.Name -lt $m4 })) {
        Copy-Item -LiteralPath $migration.FullName -Destination $scratchMigrations
    }

    $password = [guid]::NewGuid().ToString('N')
    $env:TEST_SUPABASE_DB_PORT = [string]$dbPort
    $env:TEST_SUPABASE_HTTP_PORT = [string]$httpPort
    $env:TEST_STACK_ID = $projectId
    $env:TEST_DATABASE_URL = "postgresql://shoppilot_api:${password}@127.0.0.1:${dbPort}/postgres"
    $env:TEST_ADMIN_DATABASE_URL = "postgresql://postgres:postgres@127.0.0.1:${dbPort}/postgres"
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:RAG_ACCEPTANCE = '0'
    $env:KB_LIVE_GEMINI = '0'
    $env:MEMORY_LIVE = '0'
    $env:AGENT_LIVE = '0'
    $env:TICKET_LIVE = '0'
    $env:PHASE13_LIVE = '0'
    $env:PHASE14_LIVE = '0'
    if ($Mode -in @('Phase18Upgrade', 'Phase18Rollback', 'Phase23Upgrade') -or
        ($Offline -and $Mode -in @('All', 'Fresh', 'Verify', 'Targeted', 'Browser', 'DockerApi', 'Eval', 'Phase13Manual', 'Phase16Rollback'))) {
        $env:GEMINI_API_KEY = ''
        $env:GEMINI_SHARED_BUDGET = 'false'
    }
    # Recovery race tests control their own sweeps; avoid a lifespan timer
    # racing fixtures during the ordinary full-suite run.
    $env:INGESTION_RECOVERY_INTERVAL_SECONDS = '3600'

    Write-Host "Starting $projectId on loopback API $httpPort and database $dbPort."
    $startAttempted = $true
    Invoke-IsolatedSupabase start -x 'studio,imgproxy,edge-runtime,logflare,vector' | Out-Null
    $stack = Invoke-IsolatedSupabase status --output json | Out-String | ConvertFrom-Json
    $dbEndpoint = [uri]$stack.DB_URL
    $httpEndpoint = [uri]$stack.API_URL
    $storageEndpoint = [uri]$stack.STORAGE_S3_URL
    if (
        $dbEndpoint.Host -ne '127.0.0.1' -or $dbEndpoint.Port -ne $dbPort -or
        $httpEndpoint.Host -ne '127.0.0.1' -or $httpEndpoint.Port -ne $httpPort -or
        $storageEndpoint.Host -ne '127.0.0.1' -or $storageEndpoint.Port -ne $httpPort -or
        -not $stack.SERVICE_ROLE_KEY
    ) {
        throw 'The disposable stack did not report the configured database, API, and Storage endpoints.'
    }
    $env:TEST_SUPABASE_SERVICE_ROLE_KEY = $stack.SERVICE_ROLE_KEY

    if ($integratedEvaluation) {
        New-Item -ItemType Directory -Path $EvaluationArtifactDir -Force | Out-Null
        $stackIdentity = [ordered]@{
            id = $projectId
            started_at = (Get-Date).ToUniversalTime().ToString('o')
            api_url = "http://127.0.0.1:$httpPort"
            database_host = '127.0.0.1'
            database_port = $dbPort
            storage_port = $httpPort
            cleanup = 'pending_owned_stack_teardown'
        } | ConvertTo-Json
        [IO.File]::WriteAllText((Join-Path $EvaluationArtifactDir 'stack.json'), $stackIdentity)
    }

    if ($Mode -eq 'Fresh') {
        Invoke-TestPython -B $prep fresh-replay
        return
    }

    Invoke-TestPython -B $prep before-m4
    foreach ($migration in ($migrations | Where-Object { $_.Name -ge $m4 -and $_.Name -lt $claims })) {
        Copy-Item -LiteralPath $migration.FullName -Destination $scratchMigrations
    }
    Invoke-IsolatedSupabase migration up --local
    $snapshot = Join-Path $scratch 'before-claims.json'
    Invoke-TestPython -B $prep before-claims --snapshot $snapshot
    foreach ($migration in ($migrations | Where-Object { $_.Name -ge $claims -and $_.Name -lt $phase8 })) {
        Copy-Item -LiteralPath $migration.FullName -Destination $scratchMigrations
    }
    Invoke-IsolatedSupabase migration up --local
    Invoke-TestPython -B $prep after-claims --snapshot $snapshot
    Invoke-TestPython -B $prep after-migrations
    $ticketSnapshot = Join-Path $scratch 'before-phase8.json'
    Invoke-TestPython -B $prep before-phase8 --snapshot $ticketSnapshot
    foreach ($migration in ($migrations | Where-Object { $_.Name -ge $phase8 -and $_.Name -lt $phase9 })) {
        Copy-Item -LiteralPath $migration.FullName -Destination $scratchMigrations
    }
    Invoke-IsolatedSupabase migration up --local
    Invoke-TestPython -B $prep after-phase8 --snapshot $ticketSnapshot
    $chatSnapshot = Join-Path $scratch 'before-phase9.json'
    Invoke-TestPython -B $prep before-phase9 --snapshot $chatSnapshot
    foreach ($migration in ($migrations | Where-Object { $_.Name -ge $phase9 -and $_.Name -lt $phase11 })) {
        Copy-Item -LiteralPath $migration.FullName -Destination $scratchMigrations
    }
    Invoke-IsolatedSupabase migration up --local
    Invoke-TestPython -B $prep after-phase9 --snapshot $chatSnapshot
    $toolsSnapshot = Join-Path $scratch 'before-phase11.json'
    Invoke-TestPython -B $prep before-phase11 --snapshot $toolsSnapshot
    Copy-Item -LiteralPath (Join-Path $repo "supabase\migrations\$phase11") -Destination $scratchMigrations
    Invoke-IsolatedSupabase migration up --local
    Invoke-TestPython -B $prep after-phase11 --snapshot $toolsSnapshot
    foreach ($migration in ($migrations | Where-Object { $_.Name -gt $phase11 -and $_.Name -le $phase12 })) {
        Copy-Item -LiteralPath $migration.FullName -Destination $scratchMigrations
        Invoke-IsolatedSupabase migration up --local
    }
    $phase13Snapshot = Join-Path $scratch 'before-phase13.json'
    Invoke-TestPython -B $prep before-phase13 --snapshot $phase13Snapshot
    foreach ($migration in ($migrations | Where-Object { $_.Name -gt $phase12 -and $_.Name -le $phase13Review })) {
        Copy-Item -LiteralPath $migration.FullName -Destination $scratchMigrations
        Invoke-IsolatedSupabase migration up --local
    }
    Invoke-TestPython -B $prep after-phase13 --snapshot $phase13Snapshot
    $decisionSnapshot = Join-Path $scratch 'before-phase13-decisions.json'
    Invoke-TestPython -B $prep before-phase13-decisions --snapshot $decisionSnapshot
    foreach ($migration in ($migrations | Where-Object { $_.Name -gt $phase13Review -and $_.Name -le $phase13Decisions })) {
        Copy-Item -LiteralPath $migration.FullName -Destination $scratchMigrations
        Invoke-IsolatedSupabase migration up --local
    }
    [string[]]$retention = if ($Mode -in @('Phase16Upgrade', 'Phase16Rollback', 'Phase18Upgrade', 'Phase18Rollback', 'Phase23Upgrade')) {
        '--retain-reservation'
    }
    Invoke-TestPython -B $prep after-phase13-decisions --snapshot $decisionSnapshot @retention
    $handoffSnapshot = Join-Path $scratch 'before-phase13-handoff.json'
    Invoke-TestPython -B $prep before-phase13-handoff --snapshot $handoffSnapshot
    foreach ($migration in ($migrations | Where-Object { $_.Name -gt $phase13Decisions -and $_.Name -le $phase13Handoff })) {
        Copy-Item -LiteralPath $migration.FullName -Destination $scratchMigrations
        Invoke-IsolatedSupabase migration up --local
    }
    Invoke-TestPython -B $prep after-phase13-handoff --snapshot $handoffSnapshot
    Copy-Item -LiteralPath (Join-Path $repo "supabase\migrations\$phase13Clarification") -Destination $scratchMigrations
    Invoke-IsolatedSupabase migration up --local
    Invoke-TestPython -B $prep check-final-phase13
    if ($Mode -eq 'Phase14Upgrade') {
        Push-Location -LiteralPath $apiDir
        try {
            Invoke-TestPython -B -m tests.phase14_upgrade before (Join-Path $scratch 'before-phase14.json')
        } finally { Pop-Location }
    }
    $phase14Migrations = $migrations | Where-Object { $_.Name -gt $phase13Clarification }
    if ($Mode -in @('Phase14Upgrade', 'Phase16Upgrade', 'Phase16Rollback', 'Phase18Upgrade', 'Phase23Upgrade')) {
        $phase14Migrations = $phase14Migrations | Where-Object { $_.Name -le '20261202100000_phase_14_guardrails.sql' }
    }
    if ($phase14Migrations) {
        foreach ($migration in $phase14Migrations) {
            Copy-Item -LiteralPath $migration.FullName -Destination $scratchMigrations
        }
        Invoke-IsolatedSupabase migration up --local
    }
    if ($Mode -eq 'Phase14Upgrade') {
        Push-Location -LiteralPath $apiDir
        try {
            Invoke-TestPython -B -m tests.phase14_upgrade after (Join-Path $scratch 'before-phase14.json')
        } finally { Pop-Location }
        return
    }
    if ($Mode -in @('Phase16Upgrade', 'Phase16Rollback', 'Phase18Upgrade', 'Phase23Upgrade')) {
        $overviewSnapshot = Join-Path $scratch 'before-phase16.json'
        Invoke-TestPython -B $prep before-phase16 --snapshot $overviewSnapshot
        $overviewMigration = '20261202110000_phase_16_admin_overview.sql'
        Copy-Item -LiteralPath (Join-Path $repo "supabase\migrations\$overviewMigration") -Destination $scratchMigrations
        Invoke-IsolatedSupabase migration up --local
        Invoke-TestPython -B $prep after-phase16 --snapshot $overviewSnapshot
        $workspaceMigration = '20261202120000_phase_16_admin_workspaces.sql'
        Copy-Item -LiteralPath (Join-Path $repo "supabase\migrations\$workspaceMigration") -Destination $scratchMigrations
        Invoke-IsolatedSupabase migration up --local
        Invoke-TestPython -B $prep after-phase16-workspaces --snapshot $overviewSnapshot
        if ($Mode -eq 'Phase16Rollback') {
            $env:E2E_ANON_KEY = $stack.ANON_KEY
            Push-Location -LiteralPath $apiDir
            try { Invoke-TestPython -B -m tests.phase13_rollback --phase16 }
            finally { Pop-Location }
        }
        if ($Mode -in @('Phase18Upgrade', 'Phase23Upgrade')) {
            $commerceSnapshot = Join-Path $scratch 'before-phase18.json'
            Invoke-TestPython -B $prep before-phase18 --snapshot $commerceSnapshot
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261206120000_phase_18a_commerce_customer_labels.sql') -Destination $scratchMigrations
            Invoke-IsolatedSupabase migration up --local
            Invoke-TestPython -B $prep after-phase18 --snapshot $commerceSnapshot
        }
        if ($Mode -eq 'Phase23Upgrade') {
            foreach ($mig in @(
                '20261208100000_shopping_cart_and_order_creation.sql',
                '20261209100000_inr_catalogue_repricing.sql',
                '20261209110000_refund_currency_integrity.sql'
            )) {
                Copy-Item -LiteralPath (Join-Path $repo "supabase\migrations\$mig") -Destination $scratchMigrations
            }
            Invoke-IsolatedSupabase migration up --local
            $phase23Snapshot = Join-Path $scratch 'before-phase23.json'
            Invoke-TestPython -B $prep before-phase23 --snapshot $phase23Snapshot
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210100000_commerce_lifecycle.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210110000_order_status_transitions.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210120000_pending_confirmations.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210130000_order_expiry_and_reconciliation.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210140000_payment_order_lock.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210150000_runtime_order_expiry.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210160000_order_cancellation_and_refund_decisions.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210170000_order_return_initiation.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210180000_refund_settlement_and_escalation_integration.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210190000_admin_return_disposition.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261210200000_return_disposition_cross_return_and_admin_guard.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261211100000_pending_confirmation_integrity_and_finalization.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261211110000_scoped_order_lock_and_expiry_time.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261211120000_confirmation_response_binding_and_receipts.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261211130000_ticket_categorization.sql') -Destination $scratchMigrations
            Copy-Item -LiteralPath (Join-Path $repo 'supabase\migrations\20261211140000_ticket_worker_autonomous_resolution.sql') -Destination $scratchMigrations
            Invoke-IsolatedSupabase migration up --local
            Invoke-TestPython -B $prep after-phase23 --snapshot $phase23Snapshot
        }
        return
    }

    Push-Location -LiteralPath $apiDir
    try {
        $pytest = @('-B', '-m', 'pytest', '-q', '-rs', '-p', 'no:cacheprovider', '--tb=short')
        if ($Mode -eq 'Targeted') {
            if (-not $TestPath) { throw 'Specify -TestPath for targeted verification.' }
            Invoke-TestPython @pytest @TestPath
        }
        if ($integratedEvaluation) {
            $env:PHASE15_EVAL_MODE = 'offline_seeded'
            $env:PHASE15_SMOKE_FAIL = if ($EvaluationSmokeFail) { '1' } else { '0' }
            $env:GEMINI_SHARED_BUDGET = 'false'
            & $python -B -m tests.evals.run_evals run --suite all --mode offline `
                --artifact-dir $EvaluationArtifactDir --deadline 600
            $integratedExit = $LASTEXITCODE
            $script:integratedExit = $integratedExit
        }
        if ($ragEvaluation -or $agentEvaluation) {
            $env:PHASE15_EVAL_MODE = switch ($Mode) {
                'RagEval' { 'offline_seeded' }
                'RagEvalEmbeddings' { 'live_embeddings' }
                'RagEvalLive' { 'live_full' }
                'AgentEval' { 'offline_seeded' }
                'AgentEvalLive' { 'live_full' }
            }
            $env:PHASE15_EVAL_ARTIFACT = $EvaluationArtifact
            $env:PHASE15_SMOKE_FAIL = if ($EvaluationSmokeFail) { '1' } else { '0' }
            $env:GEMINI_SHARED_BUDGET = if ($liveEvaluation) { 'true' } else { 'false' }
            if ($liveEvaluation) {
                $env:GEMINI_API_KEY = $env:PHASE15_EVAL_GEMINI_KEY
                $env:GEMINI_RETRY_MAX_ATTEMPTS = '1'
                $env:GEMINI_EMBEDDING_TIMEOUT_SECONDS = '6'
                $env:GEMINI_GENERATION_TIMEOUT_SECONDS = '12'
            }
            $evaluationTest = if ($agentEvaluation) { 'tests/test_agent_evaluation.py' } else { 'tests/test_rag_evaluation.py' }
            & $python @pytest $evaluationTest
            $evaluationExit = $LASTEXITCODE
            if (-not $agentEvaluation) { Invoke-TestPython -B $prep check }
            # AgentEval retains immutable synthetic records until this owned stack is discarded.
            if ($evaluationExit -ne 0) { throw "Evaluation exited $evaluationExit. See the JSON artifact." }
            return
        }
        if ($Mode -eq 'Browser') {
            $env:E2E_ANON_KEY = $stack.ANON_KEY
            $browserArgs = @('-B', '-m', 'tests.run_phase8_browser')
            if ($DockerWeb) { $browserArgs += '--docker-web' }
            if ($OverviewBrowser) { $browserArgs += '--overview-browser' }
            Invoke-TestPython @browserArgs
        }
        if ($Mode -eq 'DockerApi') {
            Invoke-TestPython -B -m tests.run_phase8_browser --docker-api
        }
        if ($Mode -eq 'TicketRollback') {
            Invoke-TestPython -B -m tests.run_phase8_browser --phase11-rollback
        }
        if ($Mode -eq 'TicketRollbackFinancial') {
            Invoke-TestPython -B -m tests.run_phase8_browser --phase11-financial-retention
            return  # Retain the synthetic financial records until the entire disposable stack is discarded.
        }
        if ($Mode -eq 'TicketLive') {
            $env:TICKET_LIVE = '1'
            $env:TICKET_LIVE_KNOWLEDGE_ONLY = if ($TicketKnowledgeOnly) { '1' } else { '0' }
            Invoke-TestPython @pytest -s 'tests/test_phase_12_live.py'
            return  # This mode owns synthetic authoritative records; discard the entire stack in finally.
        }
        if ($Mode -eq 'Phase13Live') {
            $env:PHASE13_LIVE = '1'
            if ($TestPath) {
                Invoke-TestPython @pytest -s @TestPath
            } else {
                Invoke-TestPython @pytest -s 'tests/test_phase_13_live.py'
            }
        }
        if ($Mode -eq 'Phase13Rollback') {
            $env:E2E_ANON_KEY = $stack.ANON_KEY
            Invoke-TestPython -B -m tests.phase13_rollback
            return  # Retain business records until the disposable stack is discarded.
        }
        if ($Mode -eq 'Phase14Rollback') {
            $env:E2E_ANON_KEY = $stack.ANON_KEY
            Invoke-TestPython -B -m tests.phase13_rollback --phase14
            return
        }
        if ($Mode -eq 'Phase18Rollback') {
            $env:E2E_ANON_KEY = $stack.ANON_KEY
            Invoke-TestPython -B -m tests.phase13_rollback --phase18
            return  # Preserve authoritative synthetic records until owned stack teardown.
        }
        if ($Mode -eq 'Phase14Live') {
            $env:PHASE14_LIVE = '1'
            if ($TestPath) {
                Invoke-TestPython @pytest -s @TestPath
            } else {
                Invoke-TestPython @pytest -s 'tests/test_phase14_live.py'
            }
        }
        if ($Mode -eq 'Phase13Manual') {
            $env:E2E_ANON_KEY = $stack.ANON_KEY
            Invoke-TestPython -B -m tests.run_phase8_browser --phase13-manual
            return  # The interactive operator's fixtures live until stack teardown.
        }
        if ($Mode -in @('MemoryLive', 'AgentLive', 'ToolsLive')) {
            $env:RAG_ACCEPTANCE = '1'
            $env:MEMORY_LIVE = '1'
            $livePaths = @('tests/test_phase_9_live.py')
            if ($Mode -eq 'AgentLive') {
                $env:AGENT_LIVE = '1'
                $livePaths = @('tests/test_phase_10_live.py')
                if ($TestPath) { $livePaths = $TestPath }
            }
            if ($Mode -eq 'ToolsLive') {
                $env:TOOLS_LIVE = '1'
                $env:TOOLS_LIVE_RECHECK = if ($ToolRecheck) { '1' } else { '0' }
                $env:PYTHONIOENCODING = 'utf-8'
                $livePaths = @('tests/test_phase_11_live.py')
                if ($TestPath) { $livePaths = $TestPath }
            }
            & $python @pytest -v -s @livePaths
            $memoryExit = $LASTEXITCODE
            Invoke-TestPython -B $prep check
            if ($memoryExit -ne 0) { throw "Live conversation memory acceptance exit code: $memoryExit." }
        }
        if ($Mode -in @('Verify', 'All')) {
            Invoke-TestPython @pytest `
                'tests/test_rag_query_integration.py::TestEmptyRetrieval::test_no_chunks_returns_exact_message_without_generation_call' `
                'tests/test_retrieval_integration.py::TestContractsAndEdgeCases::test_configured_cutoff_uses_a_strict_boundary' `
                'tests/test_retrieval_integration.py::TestContractsAndEdgeCases::test_no_evidence_when_every_ready_chunk_fails_cutoff'
            Invoke-TestPython @pytest 'tests/test_rag_query_integration.py' 'tests/test_retrieval_integration.py'
            Invoke-TestPython @pytest -s 'tests/test_db_reliability_integration.py' `
                'tests/test_ingestion_integration.py::test_large_document_with_statement_timeout'
            $phase14Report = Join-Path $scratch 'phase14-verification.xml'
            Invoke-TestPython @pytest "--junitxml=$phase14Report"
            Invoke-TestPython -B -m tests.phase14_results $phase14Report
            $security = @(
                'tests/test_api_authorization_jwt.py', 'tests/test_api_role_privileges.py',
                'tests/test_admin_overview.py',
                'tests/test_phase18a_commerce_reads.py',
                'tests/test_admin_workspaces.py::test_function_acl_and_rls',
                'tests/test_admin_workspaces.py::test_legacy_commerce_rechecks_issued_bearers',
                'tests/test_admin_workspaces.py::test_active_account_boolean',
                'tests/test_admin_workspaces.py::test_role_gated_endpoints_recheck_issued_bearers',
                'tests/test_admin_workspaces.py::test_existing_document_mutations_recheck_banned_and_deleted_bearer',
                'tests/test_ai_context_units.py', 'tests/test_ai_context_integration.py',
                'tests/test_security_postgrest.py', 'tests/test_security_privileges.py',
                'tests/test_kb_lifecycle_acceptance.py', 'tests/test_storage_deletion_policy.py',
                'tests/test_phase_9_memory.py', 'tests/test_phase_10_postgres.py', 'tests/test_phase_11_postgres.py',
                'tests/test_phase_12_queue.py', 'tests/test_phase_12_financial_facts.py',
                'tests/test_phase_13_escalation_review.py', 'tests/test_phase_13_human_decisions.py',
                'tests/test_phase_13_handoff.py',
                'tests/test_phase_13_cross_operation.py',
                'tests/test_phase_13_live.py::test_phase13_live_acceptance[restricted-finance]',
                'tests/test_phase_13_continuation.py',
                'tests/test_phase14_admission.py'
            )
            $security += Get-ChildItem -LiteralPath 'tests' -Filter 'test_phase_6_9_*.py' -File |
                Select-Object -ExpandProperty FullName
            $security += Get-ChildItem -LiteralPath 'tests' -Filter 'test_phase_6_13_*.py' -File |
                Select-Object -ExpandProperty FullName
            Invoke-TestPython @pytest @security
        }
        if ($Mode -in @('Live', 'All')) {
            $env:RAG_ACCEPTANCE = '1'
            & $python @pytest -v -s -m live_provider 'tests/test_rag_acceptance.py'
            $ragExit = $LASTEXITCODE
            $env:KB_LIVE_GEMINI = '1'
            & $python @pytest -v -s 'tests/test_kb_lifecycle_acceptance.py'
            $kbExit = $LASTEXITCODE
            Invoke-TestPython -B $prep check
            if ($ragExit -ne 0 -or $kbExit -ne 0) {
                throw "Live Gemini acceptance exit codes: RAG $ragExit; KB lifecycle $kbExit."
            }
        }
        # The combined agent suite intentionally keeps immutable synthetic records
        # until owned stack teardown, verified in the outer finally block.
        if (-not $integratedEvaluation) { Invoke-TestPython -B $prep check }
    }
    finally {
        Pop-Location
    }
}
finally {
    try {
        if ($ownsScratch) {
            $resolvedScratch = (Resolve-Path -LiteralPath $scratch).Path
            if (
                $resolvedScratch -ne $scratch -or
                (Get-Item -LiteralPath $resolvedScratch -Force).Attributes -band
                    [IO.FileAttributes]::ReparsePoint
            ) {
                throw 'Unexpected disposable workspace path. Automatic cleanup stopped.'
            }
            if ($startAttempted) {
                $writtenConfig = Get-Content -LiteralPath $scratchConfig -Raw
                if ($writtenConfig -notmatch ('(?m)^project_id = "' + $projectId + '"\r?$')) {
                    throw 'Unexpected Supabase project identity. Automatic cleanup stopped.'
                }
                Invoke-IsolatedSupabase stop --no-backup
                $containers = & docker.exe ps --all --format '{{.Names}}'
                if ($LASTEXITCODE -ne 0) { throw 'Unable to verify disposable containers.' }
                $volumes = & docker.exe volume ls --format '{{.Name}}'
                if ($LASTEXITCODE -ne 0) { throw 'Unable to verify disposable volumes.' }
                if (($containers + $volumes) -match [regex]::Escape($projectId)) {
                    throw 'Disposable Docker resources remain after teardown.'
                }
                Write-Host "Verified $projectId has no remaining containers or volumes."
                if (($agentEvaluation -and (Test-Path -LiteralPath $EvaluationArtifact -PathType Leaf)) -or
                    $integratedEvaluation) {
                    if ($agentEvaluation) {
                        Push-Location -LiteralPath $apiDir
                        try {
                            Invoke-TestPython -B -c 'import sys; from pathlib import Path; from tests.evals.report import verify_agent_cleanup; verify_agent_cleanup(Path(sys.argv[1]), sys.argv[2])' $EvaluationArtifact $projectId
                        }
                        finally { Pop-Location }
                    }
                    if ($integratedEvaluation) {
                        $cleanup = [ordered]@{
                            status = 'pass'
                            stack_id = $projectId
                            containers_absent = $true
                            volumes_absent = $true
                            verified_at = (Get-Date).ToUniversalTime().ToString('o')
                        } | ConvertTo-Json
                        [IO.File]::WriteAllText(
                            (Join-Path $EvaluationArtifactDir 'cleanup.json'), $cleanup
                        )
                        $hasChild = (Test-Path -LiteralPath (Join-Path $EvaluationArtifactDir 'rag.json') -PathType Leaf) -or
                            (Test-Path -LiteralPath (Join-Path $EvaluationArtifactDir 'agent.json') -PathType Leaf)
                        if ($hasChild) {
                            Push-Location -LiteralPath $apiDir
                            try {
                                & $python -B -m tests.evals.run_evals report `
                                    --source $EvaluationArtifactDir --out $EvaluationArtifactDir
                                if ($LASTEXITCODE -ne 0) {
                                    throw "Evaluation manifest assembly exited $LASTEXITCODE."
                                }
                            }
                            finally { Pop-Location }
                        }
                    }
                }
            }
            Remove-Item -LiteralPath $resolvedScratch -Recurse -Force
            Write-Host "Removed disposable workspace for $projectId."
        }
    }
    finally {
        foreach ($key in $envKeys) {
            [Environment]::SetEnvironmentVariable($key, $savedEnv[$key], 'Process')
        }
    }
}
if ($integratedEvaluation -and $null -ne $script:integratedExit) {
    exit $script:integratedExit
}
