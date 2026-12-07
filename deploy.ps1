Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$projectRoot = $PSScriptRoot

if (-not (Test-Path $projectRoot)) {
    throw "Project root not found: $projectRoot"
}

$pythonExe = Join-Path $projectRoot 'venv\Scripts\python.exe'
if (-not (Test-Path $pythonExe)) {
    throw "Python venv executable not found: $pythonExe"
}

Set-Location $projectRoot

function Invoke-CheckedCommand {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][scriptblock]$Command
    )

    Write-Host "Deploy step: $Name"
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw "$Name failed with exit code $LASTEXITCODE"
    }
}

function Set-EnvFileValue {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Value
    )

    if ([string]::IsNullOrWhiteSpace($Value)) {
        return
    }

    $lines = if (Test-Path $Path) { [System.IO.File]::ReadAllLines($Path) } else { @() }
    $prefix = "$Name="
    $found = $false
    # @() keeps an array even for a one-line file, so += appends a line, not text.
    $updated = @(foreach ($line in $lines) {
        if ($line.StartsWith($prefix, [System.StringComparison]::Ordinal)) {
            $found = $true
            "$Name=$Value"
        } else {
            $line
        }
    })
    if (-not $found) {
        $updated += "$Name=$Value"
    }

    # Keep secrets out of logs and out of Git; .env is ignored by design.
    [System.IO.File]::WriteAllLines($Path, [string[]]$updated, (New-Object System.Text.UTF8Encoding($false)))
}

try {
    Set-EnvFileValue -Path (Join-Path $projectRoot '.env') -Name 'GEMINI_API_KEY' -Value $env:GEMINI_API_KEY
} catch {
    # Deployment must still recover the bot when the runner cannot edit the protected .env file.
    Write-Warning "Could not update GEMINI_API_KEY in .env; keeping the server value unchanged."
}

# Feature secrets go to a separate git-ignored file the runner owns (the main
# .env is protected); config.py loads it after .env.
$secretsFile = Join-Path $projectRoot '.env.secrets'
foreach ($name in @('NEW_PRODUCTS_RETAIL_YML_URL', 'NEW_PRODUCTS_OPT_YML_URL', 'NEW_PRODUCTS_CHAT_ID')) {
    $value = [Environment]::GetEnvironmentVariable($name)
    if ([string]::IsNullOrWhiteSpace($value)) { continue }
    try {
        Set-EnvFileValue -Path $secretsFile -Name $name -Value $value
        Write-Host "Secret $name written to .env.secrets"
    } catch {
        Write-Warning "Could not write $name to .env.secrets: $($_.Exception.Message)"
    }
}

Invoke-CheckedCommand -Name 'git remote configuration' -Command {
    & git -c "safe.directory=$projectRoot" remote set-url origin https://github.com/MaxSaiets/Aksan_telegram_bot.git
}
Invoke-CheckedCommand -Name 'git fetch' -Command {
    & git -c "safe.directory=$projectRoot" fetch origin
}
Invoke-CheckedCommand -Name 'git reset' -Command {
    & git -c "safe.directory=$projectRoot" reset --hard origin/main
}

$shortSha = (& git -c "safe.directory=$projectRoot" rev-parse --short HEAD).Trim()

Invoke-CheckedCommand -Name 'pip upgrade' -Command { & $pythonExe -m pip install --upgrade pip }
Invoke-CheckedCommand -Name 'requirements installation' -Command { & $pythonExe -m pip install -r requirements.txt }
Invoke-CheckedCommand -Name 'optional dependency installation' -Command { & $pythonExe -m pip install telethon cryptg }

# First deploy on the local SQLite database: copy the existing Supabase data once.
$localDb = Join-Path $projectRoot 'data\aksan.db'
if (-not (Test-Path $localDb)) {
    try {
        & $pythonExe scripts\migrate_supabase_to_sqlite.py
        if ($LASTEXITCODE -ne 0) { Write-Warning "Supabase migration exited with code $LASTEXITCODE" }
    } catch {
        Write-Warning "Supabase migration failed: $_"
    }
}

Restart-Service aksan_bot_polling
Restart-Service aksan_bot_worker
& $pythonExe -m app.services.deploy_notify $shortSha

Write-Host "Deploy completed successfully for $projectRoot."
