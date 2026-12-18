$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnvFile = Join-Path $ProjectRoot ".env"

if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
    throw ".env was not found. Run scripts\install.ps1 first."
}

$values = @{}
foreach ($line in Get-Content -LiteralPath $EnvFile) {
    if ($line -match '^\s*#' -or $line -notmatch '^\s*([^=]+?)\s*=(.*)$') {
        continue
    }
    $values[$Matches[1].Trim()] = $Matches[2].Trim()
}

if ($values["CONTROL_BOT_TOKEN"]) {
    Write-Output "Checking Control Bot token with Telegram getMe (token hidden)..."
    $python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $python) {
        $env:MODEL_BOT_SETUP_TOKEN = $values["CONTROL_BOT_TOKEN"]
        & $python (Join-Path $ProjectRoot "scripts\validate-telegram-token.py")
        $tokenCheck = $LASTEXITCODE
        Remove-Item Env:MODEL_BOT_SETUP_TOKEN -ErrorAction SilentlyContinue
        if ($tokenCheck -ne 0) {
            Write-Output "Control bot token: INVALID or Telegram API unreachable"
        }
    } else {
        Write-Output "Control bot token: configured, but virtualenv missing"
    }
} else {
    Write-Output "Control bot token: MISSING"
}
if ($values["MASTER_KEY"] -and $values["BROKER_ADMIN_TOKEN"]) {
    Write-Output "Encryption and Broker credentials: configured (values hidden)"
} else {
    Write-Output "Encryption or Broker credentials: MISSING"
}

$brokerUrl = $values["BROKER_URL"]
if (-not $brokerUrl) {
    $port = if ($values["BROKER_PORT"]) { $values["BROKER_PORT"] } else { "8000" }
    $brokerUrl = "http://127.0.0.1:$port"
}
try {
    $health = Invoke-RestMethod -Uri "$($brokerUrl.TrimEnd('/'))/health" -TimeoutSec 5
    Write-Output "Broker: $($health.status), config version $($health.config_version)"
} catch {
    Write-Output "Broker: NOT RESPONDING at configured BROKER_URL"
}

$controlProcesses = @(Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -and $_.CommandLine.Contains("app.control_bot.main")
})
$brokerProcesses = @(Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -and $_.CommandLine.Contains("app.broker.main")
})
Write-Output "Control Bot process count: $($controlProcesses.Count)"
Write-Output "Broker process count: $($brokerProcesses.Count)"

$dataDir = $values["BASE_DATA_DIR"]
if (-not $dataDir) { $dataDir = "data" }
if (-not [System.IO.Path]::IsPathRooted($dataDir)) {
    $dataDir = Join-Path $ProjectRoot $dataDir
}
$database = Join-Path $dataDir "admin\control.db"
if (Test-Path -LiteralPath $database) {
    if (Test-Path -LiteralPath $python) {
        $env:MODEL_BOT_CONTROL_DB = $database
        $counts = & $python -c "import os,sqlite3; c=sqlite3.connect(os.environ['MODEL_BOT_CONTROL_DB']); print(*c.execute('select (select count(*) from admin_users),(select count(*) from bots where enabled=1)').fetchone())"
        Remove-Item Env:MODEL_BOT_CONTROL_DB -ErrorAction SilentlyContinue
        $parts = "$counts".Trim() -split '\s+'
        if ($parts.Count -ge 2) {
            Write-Output "Authorized admin records: $($parts[0])"
            Write-Output "Enabled worker bots: $($parts[1])"
        }
    }
}

$logDir = Join-Path $dataDir "admin\logs"
$controlLog = Join-Path $logDir "control.err.log"
if (Test-Path -LiteralPath $controlLog) {
    $recent = Get-Content -LiteralPath $controlLog -Tail 100
    if ($recent -match "Telegram server says - Unauthorized") {
        Write-Output "Control Bot diagnosis: Telegram rejected CONTROL_BOT_TOKEN. Run install.ps1 -Force with a current BotFather token."
    } elseif ($recent -match "Polling stopped") {
        Write-Output "Control Bot exited. Inspect data\admin\logs\control.err.log for the startup error."
    }
}

try {
    $task = Get-ScheduledTask -TaskName "ModelBot-Autostart" -ErrorAction Stop
    Write-Output "Windows autostart task: $($task.State)"
} catch {
    Write-Output "Windows autostart task: NOT REGISTERED"
}
